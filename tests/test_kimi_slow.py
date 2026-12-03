"""The real Kimi Code CLI against a hub and a bridge from this checkout, end to end: what a Kimi
window shows must be what the hub shows. Kimi is installed from npm into the sandbox
(@moonshot-ai/kimi-code; KAPTYORKA_TEST_KIMI_VERSION pins a version) and talks to a tiny local
OpenAI-compatible model (tests/fakes/openai_server.py), so no Moonshot account is needed.

All in a sandbox: HOME, KIMI_CODE_HOME and KAPTYORKA_HOME in a temp folder, Kimi's update
check, telemetry and client-config lookups off or pointed at the fake model, `kaptyorka join
--only kimi` there (its hooks block in config.toml and its MCP entry in mcp.json), a hub on a
free port, `kaptyorka bridge`, and Kimi windows in tmux on a private socket. Leaving is the
`kaptyorka leave` code path for Kimi without the bridge service (that one is the real
machine's). Only processes this test started are stopped.

Run with: pytest -m slow tests/test_kimi_slow.py (needs node >= 22.19, npm and tmux; one at a
time, like the other slow tests; a few minutes)."""
import contextlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from kaptyorka.store import session_id

SRC = Path(__file__).resolve().parents[1] / "src"
FAKE = Path(__file__).resolve().parent / "fakes" / "openai_server.py"
BEAT_S = 10  # bridge.HEARTBEAT_S
SOON_S = BEAT_S + 8  # "within one beat": a beat, plus the time a beat and the hub take


def _node_ok() -> bool:
    try:
        out = subprocess.run(["node", "--version"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    m = re.match(r"v(\d+)\.(\d+)", out.strip())
    return bool(m) and (int(m.group(1)), int(m.group(2))) >= (22, 19)


pytestmark = [pytest.mark.slow,
              pytest.mark.skipif(shutil.which("npm") is None or not _node_ok(),
                                 reason="needs node >= 22.19 and npm"),
              pytest.mark.skipif(shutil.which("tmux") is None, reason="no tmux on PATH"),
              pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait(what: str, seconds: float, check, info=lambda: ""):
    """check()'s first true answer within `seconds`, else fail with info()."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            got = check()
        except (OSError, ValueError, KeyError, TypeError):
            got = None
        if got:
            return got
        if time.monotonic() > deadline:
            raise AssertionError(f"{what}: not within {seconds:.0f} s\n{info()}")
        time.sleep(0.5)


def call(url: str, method: str = "GET", body=None, headers=None, timeout: float = 10):
    data = json.dumps(body).encode() if body is not None else None
    h = dict(headers or {})
    if data is not None:
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw, status = r.read(), r.status
    except urllib.error.HTTPError as e:
        raw, status = e.read(), e.code
    try:
        return status, json.loads(raw) if raw else None
    except ValueError:
        return status, raw.decode(errors="replace")


def _alive(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return False


class Window:
    def __init__(self, world, target, pid, folder):
        self.world, self.target, self.pid, self.folder = world, target, pid, folder
        self.sid = ""

    def alive(self) -> bool:
        return _alive(self.pid)

    def screen(self) -> str:
        r = self.world.tmux("capture-pane", "-p", "-t", self.target, check=False)
        return "\n".join(line for line in r.stdout.splitlines() if line.strip())[-3000:]

    def say(self, text: str):
        """Type a line and send it: the Enter apart, or Kimi takes it as a pasted newline."""
        self.world.tmux("send-keys", "-t", self.target, "-l", text)
        time.sleep(0.5)
        self.world.tmux("send-keys", "-t", self.target, "Enter")

    def close(self):
        self.world.tmux("kill-window", "-t", self.target, check=False)
        wait("the kimi process ended", 20, lambda: not self.alive())


class World:
    def __init__(self, root: Path):
        self.root, self.procs, self.logs = root, [], []
        self.home = root / "home"
        self.kimi_home = self.home / ".kimi-code"
        self.kimi_home.mkdir(parents=True)
        (root / "bin").mkdir()
        self.exe = root / "bin" / "kaptyorka"  # this checkout's code, as join records it
        self.exe.write_text(f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(SRC)!r})\n"
                            "from kaptyorka.cli import entry\nsys.exit(entry())\n")
        self.exe.chmod(0o755)
        self.npm = root / "npm"
        self.model_port = free_port()
        self.requests = root / "model-requests.jsonl"
        keep = {k: v for k, v in os.environ.items()
                if not k.startswith(("KIMI", "KAPTYORKA", "CLAUDE", "XDG_", "TMUX", "OPENCODE"))}
        self.env = {**keep, "HOME": str(self.home), "TERM": "xterm-256color",
                    "KIMI_CODE_HOME": str(self.kimi_home),
                    "KIMI_CODE_NO_AUTO_UPDATE": "1", "KIMI_DISABLE_TELEMETRY": "1",
                    "KIMI_CODE_REGION_MARKER": "off", "KIMI_CODE_TRUST_WORKSPACE": "1",
                    # its client-config and forced-upgrade lookups go to the fake model (404)
                    "KIMI_CODE_BASE_URL": f"http://127.0.0.1:{self.model_port}",
                    "KAPTYORKA_HOME": str(self.home / ".kaptyorka"),
                    "KAPTYORKA_SKIP_SERVICE": "1",
                    "PATH": f"{self.npm / 'node_modules/.bin'}:{root / 'bin'}:{os.environ.get('PATH', '')}"}
        self.sock = f"kap-kimi-{os.getpid()}-{int(time.time())}"
        self.folders = {}
        for name in ("proj-a", "proj-b"):
            self.folders[name] = root / "w" / name
            self.folders[name].mkdir(parents=True)
        self.version = ""

    # --- processes -------------------------------------------------------------------
    def spawn(self, name, argv, cwd, env=None):
        log = open(self.root / f"{name}.log", "w")
        self.logs.append(log)
        p = subprocess.Popen(argv, cwd=cwd, env=env or self.env, stdout=log,
                             stderr=subprocess.STDOUT, start_new_session=True)
        self.procs.append(p)
        return p

    def log(self, name, lines=40) -> str:
        f = self.home / ".kaptyorka/bridge.log" if name == "bridge" else self.root / f"{name}.log"
        text = f.read_text(errors="replace") if f.exists() else ""
        return f"--- {name}.log\n" + "\n".join(text.splitlines()[-lines:])

    def kaptyorka(self, *args, timeout=90):
        return subprocess.run([str(self.exe), *args], env=self.env, cwd=self.home,
                              capture_output=True, text=True, timeout=timeout)

    def tmux(self, *args, check=True):
        r = subprocess.run(["tmux", "-L", self.sock, "-f", "/dev/null", *args], env=self.env,
                           capture_output=True, text=True, timeout=20)
        if check:
            assert r.returncode == 0, f"tmux {args}: {r.stderr}"
        return r

    def install(self):
        version = os.environ.get("KAPTYORKA_TEST_KIMI_VERSION", "latest")
        r = subprocess.run(["npm", "install", "--prefix", str(self.npm), "--no-audit", "--no-fund",
                            f"@moonshot-ai/kimi-code@{version}"], env=self.env, cwd=self.root,
                           capture_output=True, text=True, timeout=600)
        assert r.returncode == 0, r.stdout + r.stderr
        r = subprocess.run(["kimi", "--version"], env=self.env, cwd=self.home,
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stdout + r.stderr
        self.version = r.stdout.strip()
        (self.root / "kimi-version.txt").write_text(self.version + "\n")

    def start(self):
        self.install()
        self.spawn("model", [sys.executable, str(FAKE), str(self.model_port), str(self.requests)],
                   self.root)
        # the person's own Kimi config: a provider, as `kimi provider` or /login leaves one
        (self.kimi_home / "config.toml").write_text(
            'default_model = "fake"\ntelemetry = false\n\n[providers.fake]\ntype = "openai"\n'
            f'base_url = "http://127.0.0.1:{self.model_port}/v1"\napi_key = "test"\n\n'
            '[models.fake]\nprovider = "fake"\nmodel = "fake-1"\nmax_context_size = 131072\n'
            'capabilities = ["tool_use"]\n')
        (self.kimi_home / "mcp.json").write_text(  # as Kimi writes it: no final newline
            json.dumps({"mcpServers": {"other": {"command": "true", "enabled": False}}}, indent=2))
        self.before = {n: (self.kimi_home / n).read_bytes() for n in ("config.toml", "mcp.json")}
        self.port = free_port()
        self.hub = f"http://127.0.0.1:{self.port}"
        hub_env = {**self.env, "KAPTYORKA_HOME": str(self.root / "hub")}
        self.spawn("hub", [str(self.exe), "serve", "--foreground", "--no-manager", "--port",
                           str(self.port)], self.root, hub_env)
        token = self.root / "hub" / "hub-token"
        wait("the hub's token", 30, token.exists, lambda: self.log("hub"))
        self.token = token.read_text().strip()
        wait("the hub answering", 30, lambda: self.api("GET", "/api/feed")[0] == 200,
             lambda: self.log("hub"))
        for p in self.folders:
            assert self.api("POST", "/api/projects", {"name": p})[0] == 204
        assert self.api("POST", "/api/people", {"name": "alice"})[0] == 200
        status, invite = self.api("POST", "/api/invites", {"person": "alice"})
        assert status == 200, invite
        r = self.kaptyorka("join", invite["url"], "--name", "box-1", "--only", "kimi")
        assert r.returncode == 0, r.stdout + r.stderr
        assert "Kimi: kaptyorka hooks added" in r.stdout, r.stdout
        self.token = json.loads((self.home / ".kaptyorka/config.json").read_text())["token"]
        r = subprocess.run(["kimi", "doctor"], env=self.env, cwd=self.home, capture_output=True,
                           text=True, timeout=60)  # Kimi loads the file with our hooks in it
        assert r.returncode == 0 and "All checked config files are valid" in r.stdout, \
            r.stdout + r.stderr
        self.spawn("bridge", [str(self.exe), "bridge"], self.home)
        self.tmux("new-session", "-d", "-s", "base", "-x", "200", "-y", "50", "--", "cat")

    def stop(self):
        with contextlib.suppress(Exception):
            self.tmux("kill-server", check=False)
        with contextlib.suppress(OSError):
            os.unlink(Path(os.environ.get("TMUX_TMPDIR") or "/tmp") / f"tmux-{os.getuid()}" / self.sock)
        for p in reversed(self.procs):
            with contextlib.suppress(OSError):
                os.killpg(p.pid, signal.SIGTERM)
        for p in reversed(self.procs):
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    os.killpg(p.pid, signal.SIGKILL)
                p.wait(5)
        for pid in self.leftovers():  # what Kimi started by itself (the MCP shim)
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        for log in self.logs:
            log.close()

    def leftovers(self):
        want, out = f"HOME={self.home}".encode(), []
        for d in os.listdir("/proc"):
            if not d.isdigit() or int(d) == os.getpid():
                continue
            with contextlib.suppress(OSError):
                if want in Path(f"/proc/{d}/environ").read_bytes().split(b"\0") and _alive(int(d)):
                    out.append(int(d))
        return out

    # --- the hub ---------------------------------------------------------------------
    def api(self, method, path, body=None):
        return call(self.hub + path, method, body, {"Authorization": f"Bearer {self.token}"})

    def rows(self):
        status, feed = self.api("GET", "/api/feed")
        assert status == 200, feed
        return [a for a in feed["agents"] if a["tool"] == "kimi"]

    def row(self, sid):
        want = session_id(f"kimi:{sid}")
        return next((a for a in self.rows() if a["id"] == want), None)

    def why(self, *windows) -> str:
        rows = [{k: a.get(k) for k in ("id", "name", "title", "project", "activity", "status",
                                       "close", "closing", "close_error")} for a in self.rows()]
        recs = {f.name: f.read_text() for f in (self.home / ".kaptyorka/kimi").glob("*.json")} \
            if (self.home / ".kaptyorka/kimi").is_dir() else {}
        seen = subprocess.run([sys.executable, "-c", "from kaptyorka.adapters.kimi import "
                               "KimiAdapter as A\nfor s in A().sessions(): print(s)"],
                              env={**self.env, "PYTHONPATH": str(SRC)}, capture_output=True,
                              text=True, timeout=30)
        return "\n".join([f"kimi {self.version}", f"hub rows: {json.dumps(rows, indent=1)}",
                          f"hook records: {recs}",
                          f"the adapter sees: {seen.stdout}{seen.stderr[-1500:]}",
                          self.log("bridge", 25)] + [f"--- screen\n{w.screen()}" for w in windows])

    def shows(self, w, title=None, seconds=SOON_S, *others):
        return wait(f"{w.sid} on the hub" + (f" as {title!r}" if title else ""), seconds,
                    lambda: (lambda r: r if r and (title is None or r["title"] == title) else None)(self.row(w.sid)),
                    lambda: self.why(w, *others))

    def gone(self, sid, seconds=SOON_S, *windows):
        wait(f"{sid} gone from the hub", seconds, lambda: self.row(sid) is None,
             lambda: self.why(*windows))

    def close(self, sid, confirm=True):
        return self.api("POST", "/api/sessions/" + urllib.parse.quote(session_id(f"kimi:{sid}")) + "/close",
                        {"confirm": confirm})

    def model_saw(self, text: str) -> bool:
        try:
            return text in self.requests.read_text()
        except OSError:
            return False

    # --- Kimi --------------------------------------------------------------------------
    def window(self, folder, first: str) -> Window:
        """A terminal window running Kimi in this folder, with its first message sent (a Kimi
        session exists only from then on)."""
        before = set(self._records())
        r = self.tmux("new-window", "-d", "-P", "-F", "#{session_name}:#{window_index} #{pane_pid}",
                      "-c", str(self.folders[folder]), "--", "kimi")
        target, pid = r.stdout.split()
        w = Window(self, target, int(pid), folder)
        wait("kimi's input box", 60, lambda: ("Welcome to Kimi Code" in w.screen() or "Send /help for help" in w.screen()), w.screen)
        assert Path(f"/proc/{w.pid}/comm").read_text().strip() == "kimi-code", "not Kimi itself"
        time.sleep(1)
        w.say(first)
        w.sid = wait("the session's hooks", 30, lambda: next(iter(set(self._records()) - before), None),
                     lambda: self.why(w))
        return w

    def _records(self):
        d = self.home / ".kaptyorka/kimi"
        return [f.stem for f in d.glob("session_*.json")] if d.is_dir() else []

    def record(self, sid) -> dict:
        return json.loads((self.home / ".kaptyorka/kimi" / f"{sid}.json").read_text())


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    w = World(tmp_path_factory.mktemp("kimi"))
    try:
        w.start()
        yield w
    finally:
        w.stop()
    assert not w.leftovers(), "processes of the sandbox left running"


def test_a_session_shows_with_its_folder_and_title_and_a_rename(world):
    w = world.window("proj-a", "first chat")
    try:
        row = world.shows(w, "first chat")
        assert row["project"] == "proj-a", row
        assert world.record(w.sid)["pid"] == w.pid  # the hooks found the kimi process
        w.say("/title renamed chat")
        world.shows(w, "renamed chat", SOON_S)
    finally:
        w.close()
    world.gone(w.sid)  # SIGTERM-free end (the window closed): no SessionEnd, the pid went


def test_busy_and_idle_follow_the_turns(world):
    w = world.window("proj-b", "warm up")
    try:
        world.shows(w, "warm up")
        wait("idle after the first turn", SOON_S, lambda: world.row(w.sid)["activity"] == "idle",
             lambda: world.why(w))
        w.say("a long one wait:25")
        wait("busy while the turn runs", SOON_S, lambda: world.row(w.sid)["activity"] == "busy",
             lambda: world.why(w))
        wait("idle once it ended", 25 + SOON_S, lambda: world.row(w.sid)["activity"] == "idle",
             lambda: world.why(w))
    finally:
        w.close()


def test_a_hub_message_reaches_an_idle_session_at_its_next_prompt(world):
    w = world.window("proj-a", "listening chat")
    try:
        row = world.shows(w, "listening chat")
        text = f"hello from the hub {os.getpid()}-{int(time.time())}"
        status, got = world.api("POST", "/api/send", {"to": row["name"], "text": text})
        assert status == 200 and got["sent"], got
        time.sleep(BEAT_S + 2)  # Kimi has no way in while idle: nothing arrives by itself
        assert not world.model_saw(text), world.why(w)
        w.say("anything new")
        wait("the message in the model's input", 30, lambda: world.model_saw(text),
             lambda: world.why(w))
        wait("shown in the window", 15, lambda: "hello from the hub" in w.screen(), lambda: world.why(w))
    finally:
        w.close()


def test_a_hub_message_sent_during_a_turn_arrives_when_the_turn_ends(world):
    """The Stop hook starts one more turn with it: no one types."""
    w = world.window("proj-b", "busy chat")
    try:
        row = world.shows(w, "busy chat")
        w.say("working wait:12")
        wait("busy", SOON_S, lambda: world.row(w.sid)["activity"] == "busy", lambda: world.why(w))
        text = f"mid-turn note {os.getpid()}-{int(time.time())}"
        status, got = world.api("POST", "/api/send", {"to": row["name"], "text": text})
        assert status == 200 and got["sent"], got
        wait("the message in a turn of its own", 12 + 30, lambda: world.model_saw(text),
             lambda: world.why(w))
        # the turn the Stop hook started fires no Stop: idle comes from its lock going
        wait("idle after the continued turn", 2 * SOON_S,
             lambda: world.row(w.sid)["activity"] == "idle", lambda: world.why(w))
    finally:
        w.close()


def test_a_subagent_s_end_is_not_the_session_s(world):
    """A subagent's turn fires Stop under the session's id: the session stays busy, and a message
    waits for the session's own turn end, never going into the subagent."""
    w = world.window("proj-b", "boss chat")
    try:
        row = world.shows(w, "boss chat")
        w.say("delegate spawn:helper job wait:10")
        wait("busy", SOON_S, lambda: world.row(w.sid)["activity"] == "busy", lambda: world.why(w))
        text = f"for the boss {os.getpid()}-{int(time.time())}"
        status, got = world.api("POST", "/api/send", {"to": row["name"], "text": text})
        assert status == 200 and got["sent"], got
        wait("the message reaches the model", 10 + 30, lambda: world.model_saw(text),
             lambda: world.why(w))
        seen = [json.loads(line) for line in world.requests.read_text().splitlines() if text in line]
        # the session's own conversation holds the person's prompt; a subagent's does not
        assert all("delegate spawn:" in json.dumps(r["messages"]) for r in seen), world.why(w)
        wait("idle after it", 2 * SOON_S, lambda: world.row(w.sid)["activity"] == "idle",
             lambda: world.why(w))
    finally:
        w.close()


def test_the_mcp_tools_speak_as_the_session_that_calls_them(world):
    w = world.window("proj-a", "tool chat")
    try:
        world.shows(w, "tool chat")
        tools = json.loads(world.requests.read_text().splitlines()[-1]).get("tools") or []
        names = [t["function"]["name"] for t in tools]
        assert any("kaptyorka" in n and n.endswith("status") for n in names), names
        w.say("call:status:from-kimi-tool")
        # Kimi asks before a tool of an MCP server runs (manual mode): the session waits
        wait("Kimi asks the person", 30, lambda: world.record(w.sid)["state"] == "waiting",
             lambda: world.why(w))
        wait("waiting on the hub", SOON_S, lambda: world.row(w.sid)["activity"] == "waiting",
             lambda: world.why(w))
        assert world.row(w.sid).get("status") != "from-kimi-tool"
        w.world.tmux("send-keys", "-t", w.target, "Enter")  # the first choice: allow once
        wait("the hub has its status from the tool", 30,
             lambda: world.row(w.sid).get("status") == "from-kimi-tool", lambda: world.why(w))
        wait("idle after the tool's turn", SOON_S, lambda: world.row(w.sid)["activity"] == "idle",
             lambda: world.why(w))
    finally:
        w.close()


def test_two_windows_in_one_folder_are_two_sessions(world):
    a = world.window("proj-b", "left window")
    b = world.window("proj-b", "right window")
    try:
        ra, rb = world.shows(a, "left window", SOON_S, b), world.shows(b, "right window", SOON_S, a)
        assert ra["name"] != rb["name"] and a.sid != b.sid
        a.say("/title left renamed")
        world.shows(a, "left renamed", SOON_S, b)
        assert world.row(b.sid)["title"] == "right window"
    finally:
        a.close()
        b.close()


def test_new_in_a_window_moves_it_to_a_new_session(world):
    w = world.window("proj-a", "before new")
    try:
        world.shows(w, "before new")
        old = w.sid
        before = set(world._records())
        w.say("/new")
        w.sid = wait("the new session", 30, lambda: next(iter(set(world._records()) - before), None),
                     lambda: world.why(w))
        world.gone(old, SOON_S, w)
        w.say("after new")
        world.shows(w, "after new")
    finally:
        w.close()


def test_the_page_s_close_ends_the_window_and_only_it(world):
    w = world.window("proj-b", "close me")
    other = world.window("proj-b", "keep me")
    try:
        world.shows(w, "close me", SOON_S, other)
        wait("the x on its row", SOON_S, lambda: world.row(w.sid).get("close") == "ask",
             lambda: world.why(w))
        status, got = world.close(w.sid, confirm=True)
        assert status == 202, got
        wait("the kimi process ended", 2 * SOON_S, lambda: not w.alive(), lambda: world.why(w))
        world.gone(w.sid, SOON_S, other)
        assert "closed session close me as asked on the page" in world.log("bridge", 200)
        assert other.alive() and world.row(other.sid) is not None, world.why(other)
    finally:
        if w.alive():
            w.close()
        other.close()


def test_z_leaving_restores_kimi_s_files_byte_for_byte(world):
    """Last: `kaptyorka leave`'s code path for the tools, without the real bridge service."""
    r = subprocess.run([sys.executable, "-c",
                        "from kaptyorka import remove\nfrom kaptyorka.adapters.kimi import KimiAdapter\n"
                        "lines, rc = remove._undo_join([KimiAdapter()], None, 'linux', ())\n"
                        "print(lines)\nraise SystemExit(rc)"],
                       env={**world.env, "PYTHONPATH": str(SRC)}, capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    for name, was in world.before.items():
        assert (world.kimi_home / name).read_bytes() == was, name
