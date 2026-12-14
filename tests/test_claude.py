import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from helpers import write_session_file
from kaptyorka import identity, paths
from kaptyorka.adapters.base import DeliveryError, Session
from kaptyorka.adapters.claude import CLAUDE_CODE_TESTED, ClaudeAdapter


def dead_pid() -> int:
    pid = 4_000_000
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return pid
        except PermissionError:
            pass
        pid += 1


class UnixServer:
    """Accepts one connection and records the lines it receives until EOF."""

    def __init__(self, path, reply=b""):
        self.reply = reply
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(str(path))
        self.sock.listen(1)
        self.data = b""
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        conn, _ = self.sock.accept()
        with conn:
            while chunk := conn.recv(65536):
                self.data += chunk
            conn.sendall(self.reply)
        self.sock.close()

    def lines(self):
        self.thread.join(5)
        return self.data.decode().splitlines()


@pytest.fixture
def fake_claude_cli(tmp_path, monkeypatch):
    """A `claude` on PATH (so installed() is true) and a fake run that records the calls."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "claude"
    script.write_text("#!/bin/sh\nexit 1\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    class Fake:
        calls = []

        def run(self, cmd, **kw):
            self.calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "", "")

    fake = Fake()
    fake.calls = []
    return fake


@pytest.fixture
def sock_dir():
    """Short folder: macOS caps Unix socket paths at 104 bytes and its tmp_path is longer."""
    d = Path(tempfile.mkdtemp(prefix="kp", dir="/tmp"))
    yield d
    shutil.rmtree(d, ignore_errors=True)


def live_sock(tmp_path):
    p = tmp_path / "live.sock"
    p.touch()
    return p


def test_sessions_from_folder(home, tmp_path):
    write_session_file(home, pid=os.getpid(), cwd="/w/proj-a", status="idle", sock=live_sock(tmp_path))
    write_session_file(home, pid=dead_pid(), cwd="/w/gone", sock=live_sock(tmp_path))
    assert ClaudeAdapter(home).sessions() == [
        Session(f"claude:sid-{os.getpid()}", "claude-code", "proj-a", "idle", cwd="/w/proj-a")]


def test_socket_push_multiline_text(home, sock_dir):
    srv = UnixServer(sock_dir / "s.sock")
    write_session_file(home, pid=os.getpid(), sock=sock_dir / "s.sock", peer_token="P")
    ClaudeAdapter(home).deliver(f"claude:sid-{os.getpid()}", 'line1\nline2 "q" ✓')
    a, u = [json.loads(line) for line in srv.lines()]
    assert a == {"type": "auth", "token": "P"}
    assert u == {"type": "user", "message": {"role": "user", "content": 'line1\nline2 "q" ✓'}}


def test_sessions_skip_missing_socket(home, tmp_path):
    write_session_file(home, pid=os.getpid(), sock=tmp_path / "gone.sock")  # no procStart: socket rule decides
    assert ClaudeAdapter(home).sessions() == []


def own_start_time() -> str:
    """Field 22 (starttime) of /proc/<pid>/stat for this test process."""
    stat = Path(f"/proc/{os.getpid()}/stat").read_text()
    return stat[stat.rindex(")") + 2:].split()[19]


linux_proc = pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs /proc")


def test_session_without_inbox_socket_is_listed(home):
    write_session_file(home, pid=os.getpid(), extra={"messagingSocketPath": None})  # a --restricted session
    assert [s.key for s in ClaudeAdapter(home).sessions()] == [f"claude:sid-{os.getpid()}"]


def test_session_without_socket_key_is_listed(home):
    write_session_file(home, pid=os.getpid())  # no messagingSocketPath key at all
    assert [s.key for s in ClaudeAdapter(home).sessions()] == [f"claude:sid-{os.getpid()}"]


@linux_proc
def test_session_with_wrong_proc_start_is_skipped(home):
    write_session_file(home, pid=os.getpid(), extra={"messagingSocketPath": None, "procStart": "1"})  # pid reused
    assert ClaudeAdapter(home).sessions() == []


@linux_proc
def test_missing_socket_with_matching_proc_start_is_listed(home, tmp_path):
    write_session_file(home, pid=os.getpid(), sock=tmp_path / "not-yet.sock",
                       extra={"procStart": own_start_time()})
    assert [s.key for s in ClaudeAdapter(home).sessions()] == [f"claude:sid-{os.getpid()}"]


def test_push_to_session_without_socket_raises_delivery_error(home):
    write_session_file(home, pid=os.getpid(), extra={"messagingSocketPath": None})
    key = f"claude:sid-{os.getpid()}"
    with pytest.raises(DeliveryError) as e:
        ClaudeAdapter(home).deliver(key, "hi")
    assert str(e.value) == (f"claude session {key}: no inbox socket (restricted session); "
                            "it reads the hub on its next turn")


def test_socket_push_uses_newest_key_file(home, sock_dir):
    srv = UnixServer(sock_dir / "s.sock")
    write_session_file(home, pid=os.getpid(), sock=sock_dir / "s.sock")
    d = home / ".claude" / "sessions"
    (d / f"{os.getpid()}.ffff.key").write_text(json.dumps({"peerToken": "OLD"}))
    os.utime(d / f"{os.getpid()}.ffff.key", (1, 1))
    (d / f"{os.getpid()}.0000.key").write_text(json.dumps({"peerToken": "NEW"}))
    ClaudeAdapter(home).deliver(f"claude:sid-{os.getpid()}", "hi")
    assert json.loads(srv.lines()[0]) == {"type": "auth", "token": "NEW"}


def test_socket_push_error_reply_raises(home, sock_dir):
    srv = UnixServer(sock_dir / "s.sock", reply=b'{"type":"error","message":"bad token"}\n')
    write_session_file(home, pid=os.getpid(), sock=sock_dir / "s.sock", peer_token="P")
    with pytest.raises(DeliveryError, match="bad token"):
        ClaudeAdapter(home).deliver(f"claude:sid-{os.getpid()}", "hi")
    srv.lines()


def test_socket_push_without_key_file_skips_auth(home, sock_dir):
    srv = UnixServer(sock_dir / "s.sock")
    write_session_file(home, pid=os.getpid(), sock=sock_dir / "s.sock")
    ClaudeAdapter(home).deliver(f"claude:sid-{os.getpid()}", "hi")
    assert [json.loads(line)["type"] for line in srv.lines()] == ["user"]


def test_push_to_missing_socket_raises(home, tmp_path):
    write_session_file(home, pid=os.getpid(), sock=tmp_path / "none.sock", peer_token="P")
    with pytest.raises(DeliveryError):
        ClaudeAdapter(home).deliver(f"claude:sid-{os.getpid()}", "hi")
    with pytest.raises(DeliveryError):
        ClaudeAdapter(home).deliver("claude:sid-nope", "no session file")


def test_newer_version_warns_once(home, tmp_path):
    write_session_file(home, pid=os.getpid(), version="2.2.0", sock=live_sock(tmp_path))
    write_session_file(home, pid=os.getppid(), version="2.10.1", sock=live_sock(tmp_path))
    lines = []
    a = ClaudeAdapter(home, log=lines.append)
    a.sessions()
    a.sessions()
    assert len(lines) == 1
    assert lines[0] in (f"claude-code {v} is newer than tested {CLAUDE_CODE_TESTED}; push may break, pull still works"
                        for v in ("2.2.0", "2.10.1"))


def test_tested_version_does_not_warn(home, tmp_path):
    write_session_file(home, pid=os.getpid(), version="2.1.331", sock=live_sock(tmp_path))
    lines = []
    ClaudeAdapter(home, log=lines.append).sessions()
    assert lines == []


def test_configure_keeps_existing_hooks_and_is_idempotent(home, fake_claude_cli):
    settings = home / ".claude/settings.json"
    settings.parent.mkdir()
    settings.write_text('{"hooks":{"SessionStart":[{"hooks":[{"type":"command","command":"mine"}]}]},'
                        '"mcpServers":{"other":{}}}')
    a = ClaudeAdapter(home, run=fake_claude_cli.run)
    a.configure("/k")
    a.configure("/k")
    data = json.loads(settings.read_text())
    ss = data["hooks"]["SessionStart"]
    assert [h["hooks"][0]["command"] for h in ss] == ["mine", "/k hook claude-code start"]
    assert ss[1] == {"hooks": [{"type": "command", "command": "/k hook claude-code start", "timeout": 5}]}
    assert [h["hooks"][0]["command"] for h in data["hooks"]["UserPromptSubmit"]] == \
        ["/k hook claude-code prompt"]
    assert [h["hooks"][0]["command"] for h in data["hooks"]["Stop"]] == ["/k hook claude-code stop"]
    assert data["mcpServers"] == {"other": {}}
    assert ["claude", "mcp", "remove", "--scope", "user", "kaptyorka"] in fake_claude_cli.calls
    assert ["claude", "mcp", "add", "--scope", "user", "kaptyorka", "--", "/k", "mcp"] in fake_claude_cli.calls


def test_configure_replaces_hook_from_moved_install(home, fake_claude_cli):
    settings = home / ".claude/settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"hooks": {"UserPromptSubmit": [
        {"hooks": [{"type": "command", "command": "/old/kaptyorka hook claude-code prompt"}]},
        {"hooks": [{"type": "command", "command": "mine"}]}]}}))
    ClaudeAdapter(home, run=fake_claude_cli.run).configure("/k")
    ups = json.loads(settings.read_text())["hooks"]["UserPromptSubmit"]
    assert [h["hooks"][0]["command"] for h in ups] == ["/k hook claude-code prompt", "mine"]


def test_configure_writes_through_symlink(home, tmp_path, fake_claude_cli):
    real = tmp_path / "setup" / "settings.json"
    real.parent.mkdir()
    real.write_text("{}")
    (home / ".claude").mkdir()
    (home / ".claude/settings.json").symlink_to(real)
    ClaudeAdapter(home, run=fake_claude_cli.run).configure("/k")
    assert (home / ".claude/settings.json").is_symlink()
    assert "UserPromptSubmit" in json.loads(real.read_text())["hooks"]


def test_configure_leaves_broken_settings_alone(home, fake_claude_cli):
    settings = home / ".claude/settings.json"
    settings.parent.mkdir()
    settings.write_text("{not json")
    lines = []
    ClaudeAdapter(home, log=lines.append, run=fake_claude_cli.run).configure("/k")
    assert settings.read_text() == "{not json"
    assert f"left alone, not valid JSON: {settings}" in lines


def test_claude_key_matches_shim_and_bridge(home, monkeypatch, tmp_path):
    write_session_file(home, pid=os.getpid(), cwd="/w/proj-a", sock=live_sock(tmp_path))
    monkeypatch.setattr(identity, "ancestors", lambda pid: [(os.getpid(), "claude")])
    ident = identity.identify("pc", pid=1)
    s = ClaudeAdapter(home).sessions()[0]
    assert (ident.key, ident.tool, ident.project) == (s.key, s.tool, s.project)


def test_configure_quotes_exe_and_replaces_old_unquoted_hook(home, fake_claude_cli):
    settings = home / ".claude/settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"hooks": {"UserPromptSubmit": [
        {"hooks": [{"type": "command", "command": "/my dir/k hook claude-code prompt"}]}]}}))
    ClaudeAdapter(home, run=fake_claude_cli.run).configure("/my dir/k")
    ups = json.loads(settings.read_text())["hooks"]["UserPromptSubmit"]
    assert [h["hooks"][0]["command"] for h in ups] == ["'/my dir/k' hook claude-code prompt"]
    assert ["claude", "mcp", "add", "--scope", "user", "kaptyorka", "--", "/my dir/k", "mcp"] \
        in fake_claude_cli.calls


def test_label_is_session_name_user_or_derived(home, tmp_path):
    sock = live_sock(tmp_path)
    write_session_file(home, pid=os.getpid(), sock=sock, name="kaptyorka-alice", name_source="user")
    assert [s.label for s in ClaudeAdapter(home).sessions()] == ["kaptyorka-alice"]
    write_session_file(home, pid=os.getpid(), sock=sock, name="fix-the-bug", name_source="derived")
    assert [s.label for s in ClaudeAdapter(home).sessions()] == ["fix-the-bug"]
    write_session_file(home, pid=os.getpid(), sock=sock)  # no name at all
    assert [s.label for s in ClaudeAdapter(home).sessions()] == [""]


def test_background_from_session_kind(home, tmp_path):
    sock = live_sock(tmp_path)
    write_session_file(home, pid=os.getpid(), sock=sock, extra={"kind": "bg", "jobId": "j1"})
    assert [s.background for s in ClaudeAdapter(home).sessions()] == [True]
    write_session_file(home, pid=os.getpid(), sock=sock, extra={"kind": "interactive"})
    assert [s.background for s in ClaudeAdapter(home).sessions()] == [False]
    write_session_file(home, pid=os.getpid(), sock=sock, extra={"kind": "something-new"})
    assert [s.background for s in ClaudeAdapter(home).sessions()] == [False]
    write_session_file(home, pid=os.getpid(), sock=sock)  # no kind: an older Claude Code
    assert [s.background for s in ClaudeAdapter(home).sessions()] == [False]


def test_resumed_session_keeps_key_and_deliver_follows_new_pid(home, sock_dir):
    srv = UnixServer(sock_dir / "s.sock")
    write_session_file(home, pid=os.getppid(), session_id="S1", sock=live_sock(sock_dir))
    (home / ".claude" / "sessions" / f"{os.getppid()}.json").unlink()  # old process closed
    write_session_file(home, pid=os.getpid(), session_id="S1", sock=sock_dir / "s.sock")
    a = ClaudeAdapter(home)
    assert [s.key for s in a.sessions()] == ["claude:S1"]
    a.deliver("claude:S1", "hi")
    assert json.loads(srv.lines()[0])["message"]["content"] == "hi"


def test_sessions_carry_cwd(home, tmp_path):
    write_session_file(home, pid=os.getpid(), cwd="/w/proj-a", sock=live_sock(tmp_path))
    assert ClaudeAdapter(home).sessions()[0].cwd == "/w/proj-a"


def test_configure_adds_the_stop_hook_to_an_already_joined_machine(home, fake_claude_cli):
    settings = home / ".claude/settings.json"
    settings.parent.mkdir()
    entry = lambda n: {"hooks": [{"type": "command", "command": f"/k hook claude-code {n}", "timeout": 5}]}
    settings.write_text(json.dumps({"hooks": {"SessionStart": [entry("start")],
                                              "UserPromptSubmit": [entry("prompt")]}}))
    a = ClaudeAdapter(home, run=fake_claude_cli.run)
    a.configure("/k")
    a.configure("/k")
    hooks = json.loads(settings.read_text())["hooks"]
    assert hooks["Stop"] == [entry("stop")] and len(hooks["SessionStart"]) == 1


PORTABLE = "[ -x ~/.local/bin/kaptyorka ] && ~/.local/bin/kaptyorka hook claude-code {} || true"


def _portable(n):
    return {"hooks": [{"type": "command", "command": PORTABLE.format(n), "timeout": 5}]}


def test_hooks_portable_line_counts_as_present(home, fake_claude_cli):
    settings = home / ".claude/settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"hooks": {"SessionStart": [_portable("start")],
                                              "UserPromptSubmit": [_portable("prompt")]}}))
    a = ClaudeAdapter(home, run=fake_claude_cli.run)
    a.configure("/k")
    a.configure("/k")
    hooks = json.loads(settings.read_text())["hooks"]
    assert hooks["SessionStart"] == [_portable("start")]
    assert hooks["UserPromptSubmit"] == [_portable("prompt")]
    assert [h["hooks"][0]["command"] for h in hooks["Stop"]] == ["/k hook claude-code stop"]


def test_hooks_own_duplicate_of_portable_removed(home, fake_claude_cli):
    settings = home / ".claude/settings.json"
    settings.parent.mkdir()
    own = {"hooks": [{"type": "command", "command": "/venv/bin/kaptyorka hook claude-code start"}]}
    settings.write_text(json.dumps({"hooks": {"SessionStart": [_portable("start"), own]}}))
    ClaudeAdapter(home, run=fake_claude_cli.run).configure("/k")
    assert json.loads(settings.read_text())["hooks"]["SessionStart"] == [_portable("start")]


def _transcript(home, sid, lines, cwd="/w/proj-a"):
    import re
    d = home / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", cwd)
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{sid}.jsonl").write_text("\n".join(lines) + "\n")
    return d / f"{sid}.jsonl"


def test_title_is_newest_custom_else_newest_ai_and_skips_garbage():
    from kaptyorka.adapters.claude import parse_title
    ai = lambda t: json.dumps({"type": "ai-title", "aiTitle": t, "sessionId": "s"})
    custom = lambda t: json.dumps({"type": "custom-title", "customTitle": t, "sessionId": "s"})
    assert parse_title("\n".join([ai("one"), "not json {", ai("two"), '{"type":"ai-title"', "[1]"])) == "two"
    assert parse_title("\n".join([custom("mine"), ai("later auto")])) == "mine"  # /rename beats automatic
    assert parse_title("\n".join([custom("old"), custom("new"), ai("x")])) == "new"
    assert parse_title("\n".join([ai(5), json.dumps({"type": "ai-title", "aiTitle": None})])) == ""
    assert parse_title("") == ""
    long = parse_title(ai("a\x00b\x1b[31m" + "x" * 200))
    assert len(long) == 80 and "\x00" not in long and "\x1b" not in long


def test_session_reports_its_transcript_title(home, tmp_path):
    sock = live_sock(tmp_path)
    write_session_file(home, pid=os.getpid(), sock=sock, session_id="sid-1")
    assert [s.title for s in ClaudeAdapter(home).sessions()] == [""]  # no transcript yet: folder name shows
    path = _transcript(home, "sid-1", [json.dumps({"type": "ai-title", "aiTitle": "Fix the build"})])
    ad = ClaudeAdapter(home)
    assert [s.title for s in ad.sessions()] == ["Fix the build"]
    with open(path, "a") as f:
        f.write(json.dumps({"type": "custom-title", "customTitle": "proj-a on box-1"}) + "\n")
    assert [s.title for s in ad.sessions()] == ["proj-a on box-1"]  # the file changed: read again


def test_title_read_is_bounded_to_the_tail(home, monkeypatch):
    from kaptyorka.adapters import claude
    ai = lambda t: json.dumps({"type": "ai-title", "aiTitle": t})
    filler = ["x" * 1000] * 600  # about 600 KB, more than the tail
    path = _transcript(home, "sid-2", [ai("head title")] + filler + [ai("tail title")])
    reads = []
    real_open = open

    def spy(p, mode="r", *a, **k):
        f = real_open(p, mode, *a, **k)
        orig = f.read
        f.read = lambda n=-1: (reads.append(n), orig(n))[1]
        return f
    monkeypatch.setattr("builtins.open", spy)
    assert claude.read_title(path, path.stat().st_size) == "tail title"
    assert reads and all(0 < n <= claude.TITLE_TAIL for n in reads)  # never the whole file
    # a title only near the start is found by the one extra bounded read of the head
    path = _transcript(home, "sid-3", [ai("head title")] + filler)
    reads.clear()
    assert claude.read_title(path, path.stat().st_size) == "head title"
    assert all(0 < n <= claude.TITLE_TAIL for n in reads)


AI = json.dumps({"type": "ai-title", "aiTitle": "Fix the login page"})


@pytest.mark.parametrize("name, source, lines, cwd, label", [
    # /rename and `claude -n`: Claude Code says "user"; the name stays (a /rename is the title too)
    ("my-thing", "user", [AI, json.dumps({"type": "custom-title", "customTitle": "my-thing"})],
     "/w/proj-a", "my-thing"),
    ("named-one", "user", [AI], "/w/proj-a", "named-one"),
    # the automatic <folder>-<2 chars> name gives way to Claude Code's title...
    ("proj-a-7k", "derived", [AI], "/w/proj-a", ""),
    # ...but stays when there is no title yet, so the row still has a name
    ("proj-a-7k", "derived", [], "/w/proj-a", "proj-a-7k"),
    # a worker launched with -n is "user", though its name looks automatic
    ("proj-a-w3", "user", [AI], "/w/proj-a", "proj-a-w3"),
    # the manager keeps its name whatever the file says
    ("manager-x1", "derived", [AI], None, "manager-x1"),
    # an older Claude Code without nameSource: as before, the name shows
    ("proj-a-7k", None, [AI], "/w/proj-a", "proj-a-7k"),
])
def test_automatic_name_gives_way_to_the_title(home, tmp_path, name, source, lines, cwd, label):
    from kaptyorka import paths
    cwd = cwd or str(paths.home() / paths.MANAGER_DIR)
    extra = {"name": name, "nameSource": source} if source else {"name": name}
    write_session_file(home, pid=os.getpid(), cwd=cwd, sock=live_sock(tmp_path), session_id="sid-n",
                       extra=extra)
    if lines:
        _transcript(home, "sid-n", lines, cwd=cwd)
    [s] = ClaudeAdapter(home).sessions()
    assert s.label == label
    assert s.title == ("my-thing" if name == "my-thing" else "Fix the login page" if lines else "")


def test_session_reports_its_idle_time_from_the_transcript(home, tmp_path, monkeypatch):
    """Last activity is the transcript's mtime, from the stat the title check does anyway:
    no transcript, no idle time (never idle)."""
    write_session_file(home, pid=os.getpid(), sock=live_sock(tmp_path), session_id="sid-i")
    ad = ClaudeAdapter(home)
    assert [s.idle_s for s in ad.sessions()] == [None]
    path = _transcript(home, "sid-i", [AI])
    now = path.stat().st_mtime
    os.utime(path, (now - 3 * 86400, now - 3 * 86400))
    [s] = ad.sessions()
    assert 3 * 86400 - 5 < s.idle_s < 3 * 86400 + 60
    reads = []
    real_read = __import__("kaptyorka.adapters.claude", fromlist=["read_title"]).read_title
    monkeypatch.setattr("kaptyorka.adapters.claude.read_title",
                        lambda *a: (reads.append(a), real_read(*a))[1])
    [s] = ad.sessions()
    assert reads == [] and s.title == "Fix the login page"  # unchanged file: no new read
    os.utime(path, None)  # it worked just now
    assert ad.sessions()[0].idle_s < 60


@pytest.mark.parametrize("flag", [["--input-format", "stream-json"], ["--input-format=stream-json"]])
def test_push_to_an_apps_chat_view_waits_for_its_next_turn(home, sock_dir, flag):
    """Orca's chat view runs claude with --input-format stream-json: a socket push is lost there."""
    srv = UnixServer(sock_dir / "s.sock")
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", *flag])
    _started(child)
    try:
        write_session_file(home, pid=child.pid, sock=sock_dir / "s.sock")
        key = f"claude:sid-{child.pid}"
        with pytest.raises(DeliveryError) as e:
            ClaudeAdapter(home).deliver(key, "hi")
        assert "chat view (pull only)" in str(e.value)
        assert paths.push_reason(str(e.value)) == "this tool only pulls messages"
        assert srv.lines() == []
    finally:
        child.kill()
        child.wait()


def test_push_to_a_terminal_session_with_other_flags_still_goes_in(home, sock_dir):
    srv = UnixServer(sock_dir / "s.sock")
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "--output-format", "stream-json"])
    _started(child)
    try:
        write_session_file(home, pid=child.pid, sock=sock_dir / "s.sock")
        ClaudeAdapter(home).deliver(f"claude:sid-{child.pid}", "hi")
        assert json.loads(srv.lines()[-1])["message"]["content"] == "hi"
    finally:
        child.kill()
        child.wait()


@pytest.mark.skipif(not Path("/proc/self/environ").exists(), reason="needs /proc")
@pytest.mark.parametrize("answer, delivered", [('{"ok": true, "result": {"status": "accepted"}}', True),
                                               ('{"ok": false, "error": {"code": "x"}}', False)])
def test_an_orca_chat_gets_the_message_through_orcas_own_send(home, sock_dir, tmp_path, answer, delivered):
    """Orca puts its CLI and the chat's id in the session's environment; `orca agent send` hands
    the message to the chat at once. When Orca does not accept it, it waits for the next turn."""
    srv = UnixServer(sock_dir / "s.sock")
    got = tmp_path / "args"
    cli = tmp_path / "orca"
    cli.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {got}\necho '{answer}'\n")
    cli.chmod(0o755)
    chat = "06cc6411-15af-4611-8d63-42ab2b158a9c"
    env = {**os.environ, "ORCA_STRUCTURED_SESSION": "1", "ORCA_CLI_COMMAND": str(cli), "ORCA_AGENT_SESSION_ID": chat}
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "--input-format", "stream-json"], env=env)
    _started(child)
    try:
        write_session_file(home, pid=child.pid, sock=sock_dir / "s.sock")
        key = f"claude:sid-{child.pid}"
        if delivered:
            ClaudeAdapter(home).deliver(key, "hello\nteam")
        else:
            with pytest.raises(DeliveryError, match="pull only"):
                ClaudeAdapter(home).deliver(key, "hello\nteam")
        assert got.read_text() == f"agent\nsend\n{chat}\nhello\nteam\n--json\n"
        assert srv.lines() == []  # never also into the socket
    finally:
        child.kill()
        child.wait()


def _started(child):
    """Wait until the child's /proc shows its own argv (not the forking test's)."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            if b"time.sleep" in Path(f"/proc/{child.pid}/cmdline").read_bytes():
                return
        except OSError:
            pass
        time.sleep(0.02)
