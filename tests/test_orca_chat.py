"""Orca's chat view (adapters/orca.py): every tool's chat process is listed for as long as it
lives, under the key its MCP shim uses, and a hub message goes in at once through Orca's own
`orca agent send`. Each chat process is a real child process with the command line,
environment, folder and port Orca gives it (tests/fakes/orca_chat_proc.py); `orca` is a fake
script. Runs on Linux and macOS."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from kaptyorka import identity, offhub
from kaptyorka.adapters import codex, kimi, opencode, orca
from kaptyorka.adapters.base import DeliveryError
from kaptyorka.adapters.codex import CodexAdapter
from kaptyorka.adapters.cursor import CursorAdapter
from kaptyorka.adapters.kimi import KimiAdapter
from kaptyorka.adapters.opencode import OpenCodeAdapter

FAKE = str(Path(__file__).parent / "fakes" / "orca_chat_proc.py")
CHAT = "06cc6411-15af-4611-8d63-42ab2b158a9c"
SID = "ses_orcaChat1"
ACCEPTED = '{"ok": true, "result": {"status": "accepted"}}'


@pytest.fixture
def orca_cli(tmp_path):
    """A fake `orca`: writes its arguments (one per line, NUL-separated) and answers."""
    got = tmp_path / "orca-args"
    cli = tmp_path / "bin" / "orca"
    cli.parent.mkdir()

    def make(answer=ACCEPTED):
        cli.write_text(f"#!/bin/sh\nprintf '%s\\0' \"$@\" > {got}\necho '{answer}'\n")
        cli.chmod(0o755)
        return cli

    make.args = lambda: got.read_bytes().split(b"\0")[:-1] if got.exists() else None
    make.forget = lambda: got.unlink(missing_ok=True)
    make()
    return make


@pytest.fixture
def spawn(tmp_path, orca_cli):
    """Start a chat process: spawn(*args, env=..., in_chat=True, folder="proj-a")."""
    kids = []

    def start(*args, env=None, in_chat=True, folder="proj-a", argv0=None):
        cwd = tmp_path / folder
        cwd.mkdir(exist_ok=True)
        full = {**os.environ, "FAKE_POSTS": str(tmp_path / "posts"), **(env or {})}
        if in_chat:
            full.update(ORCA_STRUCTURED_SESSION="1", ORCA_AGENT_SESSION_ID=CHAT,
                        ORCA_CLI_COMMAND=str(orca_cli()))
        cmd = [sys.executable, FAKE, *args]
        if argv0:  # a wrapper's `exec -a NAME node index.js` (cursor-agent). Not Python: a
            # Python on the macOS CI runner did not keep the name (argv[0]); bash keeps it.
            cmd = ["/bin/bash", "-c", f'exec -a {argv0} /bin/bash -c "echo ready; sleep 600 & wait"']
        p = subprocess.Popen(cmd, cwd=cwd, env=full, stdout=subprocess.PIPE)
        kids.append(p)
        assert p.stdout.readline().strip() == b"ready"
        deadline = time.monotonic() + 10
        while (orca.process(p.pid) or ([], {}))[1].get("FAKE_POSTS") is None:
            assert time.monotonic() < deadline, "the child's environment never showed"
            time.sleep(0.02)
        return p, str(cwd.resolve())

    yield start
    for p in kids:
        p.kill()
        p.wait()


def posts(tmp_path):
    f = tmp_path / "posts"
    return [json.loads(line) for line in f.read_text().splitlines()] if f.exists() else []


# --- the shared helper -------------------------------------------------------------------------

def test_reads_the_argv_and_environment_of_this_users_own_process(spawn):
    p, _ = spawn("acp", env={"FAKE_SESSIONS": "[]", "SECRET_X": "a=b c"})
    argv, env = orca.process(p.pid)
    assert argv[-1] == "acp" and env["SECRET_X"] == "a=b c"
    assert orca.chat(p.pid) == orca.Chat(CHAT, env["ORCA_CLI_COMMAND"])


def test_macos_process_arguments_are_parsed():
    """KERN_PROCARGS2's layout (xnu kern_sysctl.c): argc, exec path, NUL padding, argv, env."""
    raw = ((3).to_bytes(4, sys.byteorder) + b"/usr/bin/opencode\0\0\0\0opencode\0\0acp\0"
           + b"A=1\0ORCA_AGENT_SESSION_ID=x=y\0\0\0junk\0")
    assert orca.parse_procargs(raw) == (["opencode", "", "acp"], {"A": "1", "ORCA_AGENT_SESSION_ID": "x=y"})
    assert orca.parse_procargs(b"\0\0") is None


def test_never_reads_another_users_process():
    assert orca.process(1) is None  # init / launchd: root's


def test_a_process_without_orcas_chat_marker_is_no_chat(spawn):
    p, _ = spawn("acp", in_chat=False)
    assert orca.chat(p.pid) is None
    assert orca.chat_of({"ORCA_STRUCTURED_SESSION": "1", "ORCA_AGENT_SESSION_ID": "-x"}) is None
    assert orca.chat_of({"ORCA_AGENT_SESSION_ID": CHAT}) is None  # an Orca terminal, not a chat


@pytest.mark.parametrize("answer, ok", [(ACCEPTED, True), ('{"ok": true, "result": {"status": "queued"}}', False),
                                        ('{"ok": false, "error": {"code": "x"}}', False), ("not json", False)])
def test_send_is_accepted_only_when_orca_says_so(orca_cli, answer, ok):
    cli = orca_cli(answer)
    assert orca.send(orca.Chat(CHAT, str(cli)), "--now\nhi") is ok
    # each value in one --name=value word: a text starting with -- is never read as a flag
    assert orca_cli.args() == [b"agent", b"send", f"--id={CHAT}".encode(), b"--text=--now\nhi", b"--json"]


def test_no_cli_no_send(orca_cli):
    assert orca.send(orca.Chat(CHAT, ""), "hi") is False
    assert orca.send(None, "hi") is False
    assert orca_cli.args() is None


# --- OpenCode ------------------------------------------------------------------------------------

def oc_pids(monkeypatch, *procs):
    monkeypatch.setattr(opencode, "_opencode_pids", lambda: [p.pid for p in procs])


def v2_chat(spawn):
    """OpenCode 2's `opencode acp` (a client, no port) and the private `serve --stdio --port 0`
    it starts with OPENCODE_PASSWORD (sst/opencode v2.4.1 services/standalone.ts); both carry
    Orca's chat environment, the server by inheritance."""
    acp, cwd = spawn("acp-client")
    srv, _ = spawn("serve", "--stdio", "--port", "0",
                   env={"OPENCODE_PASSWORD": "pw-secret", "FAKE_SESSIONS": json.dumps([SID])})
    return acp, srv, cwd


def test_opencode2_chat_is_listed_with_no_background_service(spawn, monkeypatch):
    acp, srv, cwd = v2_chat(spawn)
    oc_pids(monkeypatch, acp, srv)
    a = OpenCodeAdapter()
    [s] = a.sessions()
    assert (s.key, s.project, s.cwd, s.closable) == (f"opencode:{SID}", "proj-a", cwd, False)


def test_opencode2_chat_is_listed_beside_the_background_service(spawn, monkeypatch):
    """The V2 background service (`opencode serve`, no chat environment) works as before; the
    chat's `opencode acp` is no terminal window to guess a session for."""
    acp, srv, cwd = v2_chat(spawn)
    service, _ = spawn("serve", in_chat=False, folder="svc", env={"FAKE_SESSIONS": "[]"})
    oc_pids(monkeypatch, acp, srv, service)
    assert opencode._is_service(service.pid) and opencode._is_service(srv.pid)
    assert opencode._tuis() == []
    monkeypatch.setattr(opencode, "service", lambda: {"url": "http://127.0.0.1:9", "Authorization": "x"})
    monkeypatch.setattr(opencode, "_v2_unclaimed", lambda svc, skip: [])
    monkeypatch.setattr(opencode, "_v2_info", lambda svc, sid: ((None, "", None), ""))
    [s] = OpenCodeAdapter().sessions()
    assert (s.key, s.cwd, s.closable) == (f"opencode:{SID}", cwd, False)


def test_a_terminal_opencode_serve_is_still_the_service(spawn, monkeypatch):
    """Regression: a `serve` with no chat environment stays the V2 background service, never a
    window, and is not read as a chat."""
    service, _ = spawn("serve", in_chat=False, env={"FAKE_SESSIONS": "[]"})
    tui, _ = spawn("tui", in_chat=False)
    oc_pids(monkeypatch, service, tui)
    assert opencode._tuis() == [tui.pid]
    assert opencode.deaf_tuis(v2=True) == [tui.pid]


def test_opencode2_chat_gets_the_message_through_orca(spawn, monkeypatch, tmp_path, orca_cli):
    acp, srv, cwd = v2_chat(spawn)
    oc_pids(monkeypatch, acp, srv)
    OpenCodeAdapter().deliver(f"opencode:{SID}", "hello")
    assert orca_cli.args() == [b"agent", b"send", f"--id={CHAT}".encode(), b"--text=hello", b"--json"]
    assert posts(tmp_path) == []  # never also into its server
    orca_cli('{"ok": false}')
    with pytest.raises(DeliveryError, match="chat view \\(pull only\\)"):
        OpenCodeAdapter().deliver(f"opencode:{SID}", "hello")
    assert posts(tmp_path) == []


def test_opencode1_acp_chat_is_listed_and_its_shim_has_the_same_key(spawn, monkeypatch, tmp_path, orca_cli):
    """OpenCode 1's `opencode acp` listens like a TUI (seen on 1.19.5): listed as before, under
    the key its MCP shim resolves, but no terminal window to close, and pushed through Orca."""
    acp, cwd = spawn("acp", env={"FAKE_SESSIONS": json.dumps([SID])})
    oc_pids(monkeypatch, acp)
    a = OpenCodeAdapter()
    [s] = a.sessions()
    assert (s.key, s.closable) == (f"opencode:{SID}", False)
    assert identity.RESOLVERS["opencode"](acp.pid, cwd) == s.key
    a.deliver(s.key, "hello")
    assert orca_cli.args()[-2:] == [b"--text=hello", b"--json"] and posts(tmp_path) == []
    with pytest.raises(ValueError):
        a.end(s.key)  # never SIGTERM to an app's chat


# --- Codex ---------------------------------------------------------------------------------------

THREAD = "019a2d89-8fa3-7ba2-b7f1-4f96fcfb7a85"
SUB = "019a2d90-0000-7000-8000-000000000001"  # a subagent's thread, made after the chat's


@pytest.fixture
def cx_home(tmp_path, monkeypatch):
    d = tmp_path / "cx"
    d.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(d))
    monkeypatch.setattr(codex, "default_socket", lambda home=None: d / "none.sock")
    monkeypatch.setattr(CodexAdapter, "_start_daemon", lambda self: None)
    return d


def test_codex_chat_is_its_own_thread_for_shim_and_bridge(spawn, monkeypatch, cx_home, orca_cli):
    p, cwd = spawn("app-server", env={"FAKE_THREADS": json.dumps([SUB, THREAD])})
    monkeypatch.setattr(codex, "_codex_pids", lambda: [p.pid], raising=False)
    key = identity.RESOLVERS["codex"](p.pid, cwd)
    assert key == f"codex:{THREAD}"
    [s] = CodexAdapter().sessions()
    assert (s.key, s.project, s.cwd) == (key, "proj-a", cwd)
    CodexAdapter().deliver(key, "hello")
    assert orca_cli.args()[2:4] == [f"--id={CHAT}".encode(), b"--text=hello"]
    orca_cli('{"ok": false}')
    with pytest.raises(DeliveryError, match="chat view \\(pull only\\)"):
        CodexAdapter().deliver(key, "hello")


def test_a_terminal_codex_under_the_daemon_is_unchanged(spawn, monkeypatch, cx_home):
    p, cwd = spawn("app-server", in_chat=False, env={"FAKE_THREADS": json.dumps([THREAD])})
    monkeypatch.setattr(codex, "_codex_pids", lambda: [p.pid], raising=False)
    assert identity.RESOLVERS["codex"](p.pid, cwd) is None  # no daemon here: as before
    assert CodexAdapter().sessions() == []


# --- Kimi ----------------------------------------------------------------------------------------

def test_kimi_chat_gets_the_message_through_orca(spawn, home, monkeypatch, orca_cli):
    k = home / ".kimi-code"
    k.mkdir()
    monkeypatch.setenv("KIMI_CODE_HOME", str(k))
    p, cwd = spawn("acp")
    monkeypatch.setattr(kimi, "_comm", lambda pid: kimi.TITLE)
    kimi.record("start", {"hook_event_name": "SessionStart", "session_id": "session_k1",
                                 "cwd": cwd}, pid=lambda: p.pid)
    [s] = KimiAdapter().sessions()
    assert (s.key, s.closable) == ("kimi:session_k1", False)  # an app's chat: no close from the page
    KimiAdapter().deliver(s.key, "hello")
    assert orca_cli.args()[2:4] == [f"--id={CHAT}".encode(), b"--text=hello"]


# --- Cursor --------------------------------------------------------------------------------------

def test_two_opencode_chats_showing_one_session_get_nothing(spawn, monkeypatch, tmp_path, orca_cli):
    """Two chats in one folder share storage, so both can show the same newest session: the
    message must not go to a chat that may be the other's (V1 acp and V2 private serve)."""
    a1, _ = spawn("acp", env={"FAKE_SESSIONS": json.dumps([SID])})
    a2, _ = spawn("acp", env={"FAKE_SESSIONS": json.dumps([SID])})
    oc_pids(monkeypatch, a1, a2)
    with pytest.raises(DeliveryError, match="pull only"):
        OpenCodeAdapter().deliver(f"opencode:{SID}", "hello")
    _, s1, _ = v2_chat(spawn)
    _, s2, _ = v2_chat(spawn)
    oc_pids(monkeypatch, s1, s2)
    with pytest.raises(DeliveryError, match="pull only"):
        OpenCodeAdapter().deliver(f"opencode:{SID}", "hello")
    assert orca_cli.args() is None and posts(tmp_path) == []


def test_cursor_agent_is_found_and_its_chat_gets_the_message(spawn, monkeypatch, orca_cli):
    """cursor-agent is a script that runs `exec -a "$0" node index.js` with CURSOR_INVOKED_AS
    set (Cursor CLI 2026.12.15): its process is `node`, its argv[0] the command's name."""
    p, cwd = spawn("acp", argv0="cursor-agent", env={"CURSOR_INVOKED_AS": "cursor-agent"})
    assert identity._tool(p.pid, "node") == "cursor"
    monkeypatch.setattr(orca, "_own_pids", lambda: [p.pid, os.getpid()])
    CursorAdapter().deliver(f"cursor:box-1:{cwd}", "hello")
    assert orca_cli.args()[2:4] == [f"--id={CHAT}".encode(), b"--text=hello"]
    with pytest.raises(DeliveryError, match="pull only"):
        CursorAdapter().deliver("cursor:box-1:/elsewhere", "hello")


def test_two_cursor_chats_in_one_folder_are_not_told_apart(spawn, monkeypatch, orca_cli):
    p1, cwd = spawn("acp", argv0="cursor-agent", env={"CURSOR_INVOKED_AS": "cursor-agent"})
    p2, _ = spawn("acp", argv0="cursor-agent", env={"CURSOR_INVOKED_AS": "cursor-agent"})
    monkeypatch.setattr(orca, "_own_pids", lambda: [p1.pid, p2.pid])
    with pytest.raises(DeliveryError, match="pull only"):
        CursorAdapter().deliver(f"cursor:box-1:{cwd}", "hello")
    assert orca_cli.args() is None


# --- off the hub ----------------------------------------------------------------------------------

def test_a_chat_switched_off_is_neither_reported_nor_pushed(spawn, monkeypatch, home, orca_cli):
    from kaptyorka import bridge as bridge_mod
    from kaptyorka import facts
    from kaptyorka.bridge import Bridge

    monkeypatch.setattr(facts.shutil, "which", lambda n: None)  # no tool --version
    acp, srv, cwd = v2_chat(spawn)
    oc_pids(monkeypatch, acp, srv)
    key = f"opencode:{SID}"
    sent = []

    def hub(method, url, token, body=None, **kw):
        if "heartbeat" in url:
            sent.append([s["key"] for s in body["sessions"]])
            return 200, {"team": ["proj-a"]}
        return (200, [{"id": 1, "key": key, "text": "hi"}]) if "poll" in url else (200, {})
    monkeypatch.setattr(bridge_mod.http, "request", hub)
    b = Bridge({"hub": "http://127.0.0.1:9", "token": "t", "machine": "box-1"}, [OpenCodeAdapter()],
               lambda line: None)
    b.heartbeat()
    assert sent[-1] == [key]
    assert b.poll_once(wait=0) == 1 and orca_cli.args()[-2] == b"--text=hi"
    offhub.switch_key(key, True)
    b.heartbeat()
    assert sent[-1] == []
    orca_cli.forget()
    assert b.poll_once(wait=0) == 0
    assert orca_cli.args() is None
