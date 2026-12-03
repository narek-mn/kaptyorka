"""Kimi Code: the hook records, sessions, close, config writing and its undo, the hooks' hub
answers. Hook inputs are recorded from the real Kimi Code 2.8.1 (tests/test_kimi_slow.py
drives the real one end to end)."""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from kaptyorka import hook, identity, paths
from kaptyorka.adapters import all_adapters, kimi
from kaptyorka.adapters.base import DeliveryError
from kaptyorka.adapters.kimi import KimiAdapter

try:
    import tomllib
except ImportError:  # Python 3.10
    tomllib = None

SID = "session_369bdea0-1436-4b05-858f-faee1b299021"
CWD = "/w/proj-a"
# recorded from Kimi Code 2.8.1 (a TUI against a fake model), cwd and ids replaced
START = {"hook_event_name": "SessionStart", "session_id": SID, "cwd": CWD,
         "client_type": "kimi_code_cli", "source": "startup", "model": "fake", "profile": "agent"}
PROMPT = {"hook_event_name": "UserPromptSubmit", "session_id": SID, "cwd": CWD,
          "client_type": "kimi_code_cli", "session_title": "please say hi",
          "prompt": [{"type": "text", "text": "please say hi"}], "is_steer": False}
TURN = {"hook_event_name": "TurnStarted", "session_id": SID, "cwd": CWD,
        "client_type": "kimi_code_cli", "session_title": "please say hi", "turn_id": 0,
        "origin_kind": "user", "prompt": "please say hi"}
STOP = {"hook_event_name": "Stop", "session_id": SID, "cwd": CWD, "client_type": "kimi_code_cli",
        "session_title": "please say hi", "turn_id": 0, "step": 1, "first_step_of_turn": True,
        "finish_reason": "completed",
        "usage": {"inputOther": 10, "output": 2, "inputCacheCreation": 0},
        "stop_hook_active": False}
CONTINUED = {**TURN, "turn_id": 2, "origin_kind": "system_trigger", "origin_name": "stop_hook",
             "prompt": "a message from the hub"}
END = {"hook_event_name": "SessionEnd", "session_id": SID, "cwd": CWD,
       "client_type": "kimi_code_cli", "reason": "exit", "session_title": "please say hi"}
BEAT = {"hook_event_name": "SessionHeartbeat", "session_id": SID, "cwd": CWD,
        "client_type": "kimi_code_cli", "session_title": "please say hi", "uptime_ms": 60011}
# a Kimi-written state.json (2.8.1), after /title
STATE = {"id": SID, "version": 2, "cwd": CWD, "archived": False, "custom": {},
         "title": "My Renamed Chat", "titleKind": "custom", "lastPrompt": "second",
         "lastTurnReason": "completed", "createdAt": 1796290342010, "updatedAt": 1796290351125,
         "isCustomTitle": True}


@pytest.fixture
def khome(home, monkeypatch):
    k = home / ".kimi-code"
    k.mkdir()
    monkeypatch.setenv("KIMI_CODE_HOME", str(k))
    return k


@pytest.fixture
def me(monkeypatch):
    """This test process stands in for the kimi process (alive, its start time real)."""
    monkeypatch.setattr(kimi, "_comm", lambda pid: kimi.TITLE if pid == os.getpid() else "python3")
    return lambda: os.getpid()


def rec(event, data, me, now=None):
    return kimi.record(event, data, now=now, pid=me)


def session_folder(khome, sid=SID, state=STATE):
    d = khome / "sessions" / "wd_proj-a_e77298a65e4e" / sid
    (d / "agents" / "main").mkdir(parents=True)
    (d / "state.json").write_text(json.dumps(state))
    (d / "agents" / "main" / "wire.jsonl").write_text("{}\n")
    return d


def only(adapter):
    got = adapter.sessions()
    assert len(got) == 1, got
    return got[0]


def test_kimi_is_an_adapter_of_its_own():
    assert [a.tool for a in all_adapters(lambda m: None)][-1] == "kimi"
    assert identity._tool(1, "kimi-code") == "kimi"
    with pytest.raises(DeliveryError, match="pull only"):
        KimiAdapter().deliver(f"kimi:{SID}", "hi")


def test_a_session_shows_from_its_hooks_with_folder_and_title(home, khome, me):
    a = KimiAdapter(home)
    assert a.sessions() == []
    rec("start", START, me)
    s = only(a)
    assert (s.key, s.tool, s.project, s.cwd, s.activity) == (f"kimi:{SID}", "kimi", "proj-a", CWD, "idle")
    assert s.title == "" and s.closable  # no title before its first prompt; its own process
    rec("prompt", PROMPT, me)
    assert only(a).title == "please say hi"  # the hook's title until state.json is there
    session_folder(khome)
    assert only(a).title == "My Renamed Chat"  # /title, read again each time


@pytest.mark.parametrize("title", ["New Session", "", "  "])
def test_kimi_s_placeholder_title_is_no_title(home, khome, me, title):
    rec("start", START, me)
    session_folder(khome, state={**STATE, "title": title, "titleKind": "replaceable"})
    assert only(KimiAdapter(home)).title == ""


def test_busy_and_idle_follow_the_turns(home, khome, me):
    a = KimiAdapter(home)
    t = time.time()
    rec("start", START, me, t)
    rec("turn", TURN, me, t)
    lock = kimi.lock_file(khome, SID)
    lock.parent.mkdir(parents=True)
    lock.write_text("{}")  # Kimi holds it while the session writes
    s = only(a)
    assert s.activity == "busy" and s.write_s is not None
    rec("stop", STOP, me, t + 1)
    s = only(a)
    assert s.activity == "idle" and s.write_s is None and s.idle_s is not None


def test_a_turn_started_hook_that_lands_after_its_stop_is_old(home, khome, me):
    rec("start", START, me)
    rec("stop", STOP, me)
    rec("turn", TURN, me)  # both hooks ran at once; Stop wrote first
    assert only(KimiAdapter(home)).activity == "idle"
    rec("turn", {**TURN, "turn_id": 1}, me)
    assert only(KimiAdapter(home)).activity == "busy"


def test_a_continued_turn_ends_when_its_lock_goes(home, khome, me, monkeypatch):
    """Kimi fires no Stop for a turn the Stop hook started: its lock tells the end."""
    a = KimiAdapter(home)
    t = time.time()
    rec("start", START, me, t - 30)
    rec("stop", STOP, me, t - 30)
    lock = kimi.lock_file(khome, SID)
    lock.parent.mkdir(parents=True)
    rec("turn", CONTINUED, me, t - 1)
    assert only(a).activity == "busy"  # just started, before Kimi took the lock
    rec("turn", CONTINUED, me, t - 20)
    lock.write_text("{}")
    assert only(a).activity == "busy"  # still writing
    lock.unlink()
    assert only(a).activity == "idle"  # let go: the turn is over


# recorded from Kimi Code 2.8.1: a session's first turn starts a subagent (the Agent tool)
SUB_TURN = {**TURN, "origin_kind": "system_trigger", "origin_name": "subagent",
            "prompt": "sub task"}
SUB_STOP = {**STOP, "turn_id": 0, "step": 1}
MAIN_STOP = {**STOP, "turn_id": 0, "step": 2, "first_step_of_turn": False}


def test_a_subagent_s_turn_end_is_not_the_session_s(home, khome, me):
    rec("start", START, me)
    rec("turn", TURN, me)
    rec("turn", SUB_TURN, me)
    assert rec("stop", SUB_STOP, me)["sub"] is True
    assert only(KimiAdapter(home)).activity == "busy"  # the session still works
    got = rec("stop", MAIN_STOP, me)
    assert got["sub"] is False and only(KimiAdapter(home)).activity == "idle"


def test_a_subagent_never_heard_ending_is_forgotten(home, khome, me):
    t = time.time()
    rec("start", START, me, t - 2 * kimi.SUB_KEEP_S)
    rec("turn", SUB_TURN, me, t - 2 * kimi.SUB_KEEP_S)
    rec("turn", {**TURN, "turn_id": 1}, me, t)
    assert rec("stop", {**STOP, "turn_id": 1}, me, t)["sub"] is False


def test_waiting_for_a_person_and_back(home, khome, me):
    rec("start", START, me)
    rec("turn", TURN, me)
    rec("permission", {"session_id": SID, "cwd": CWD, "tool_name": "Bash"}, me)
    assert only(KimiAdapter(home)).activity == "waiting"
    rec("permitted", {"session_id": SID, "cwd": CWD, "tool_name": "Bash"}, me)
    assert only(KimiAdapter(home)).activity == "busy"
    rec("interrupt", {"session_id": SID, "cwd": CWD, "turn_id": 0, "reason": "cancelled"}, me)
    assert only(KimiAdapter(home)).activity == "idle"


def test_a_heartbeat_is_not_activity(home, khome, me):
    t = time.time()
    rec("start", START, me, t - 100)
    rec("beat", BEAT, me, t)
    assert only(KimiAdapter(home)).idle_s >= 99


def test_an_ended_session_leaves_and_is_told_once(home, khome, me):
    a = KimiAdapter(home)
    rec("start", START, me)
    only(a)
    rec("end", END, me)
    assert a.sessions() == [] and a.ended_keys == {f"kimi:{SID}"}
    rec("start", START, me)  # resumed
    assert only(a).key == f"kimi:{SID}" and a.ended_keys == set()


def test_a_dead_or_reused_pid_is_no_session(home, khome, me, monkeypatch):
    a = KimiAdapter(home)
    rec("start", START, me)
    kimi.mark(SID, pid_start="1")  # another process now has the pid
    assert a.sessions() == [] and a.ended_keys == {f"kimi:{SID}"}
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    kimi.mark(SID, pid=p.pid, pid_start="")
    assert a.sessions() == []


def test_old_records_are_pruned(home, khome, me):
    rec("start", START, me, time.time() - 2 * kimi.PRUNE_S)
    kimi.mark(SID, ended=time.time() - 2 * kimi.PRUNE_S)
    KimiAdapter(home).sessions()
    assert kimi.load_records() == {}


def test_the_shim_finds_its_session_by_its_kimi_process(home, khome, me):
    rec("start", START, me)
    assert kimi.session_key(os.getpid(), "/elsewhere") == f"kimi:{SID}"
    assert kimi.session_key(os.getpid() + 1, CWD) is None
    rec("end", END, me)  # /new: the old one ends, the new one starts in the same process
    rec("start", {**START, "session_id": "session_new"}, me)
    assert kimi.session_key(os.getpid(), CWD) == "kimi:session_new"
    rec("start", {**START, "session_id": "session_two", "cwd": "/w/proj-b"}, me)  # a server
    assert kimi.session_key(os.getpid(), "/w/proj-b") == "kimi:session_two"
    assert kimi.session_key(os.getpid(), "/w/proj-c") is None  # which one: unknown


def test_the_hook_finds_the_kimi_process_above_its_shell(monkeypatch):
    tree = {50: (40, "python3"), 40: (30, "sh"), 30: (20, "kimi-code"), 20: (1, "tmux: server")}
    monkeypatch.setattr(kimi, "_comm", lambda pid: tree.get(pid, (0, ""))[1])
    monkeypatch.setattr(kimi, "_parent", lambda pid: tree.get(pid, (0, ""))[0])
    assert kimi.kimi_pid(40) == 30
    tree[30] = (20, "node")  # a later Kimi without its title: the first non-shell parent
    assert kimi.kimi_pid(40) == 30


def test_input_naming_no_session_is_ignored(home, me):
    assert rec("start", {"cwd": CWD}, me) is None
    assert rec("start", {**START, "session_id": "../x"}, me) is None
    assert rec("nonsense", START, me) is None
    assert kimi.load_records() == {}


# --- close from the page -------------------------------------------------------------------

def test_close_sends_sigterm_to_the_proven_kimi_process(home, khome, monkeypatch):
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        monkeypatch.setattr(kimi, "_comm", lambda pid: kimi.TITLE if pid == p.pid else "x")
        kimi.record("start", START, pid=lambda: p.pid)
        a = KimiAdapter(home)
        assert only(a).closable
        a.end(f"kimi:{SID}")
        assert p.wait(5) == -signal.SIGTERM
        assert a.sessions() == []
        with pytest.raises(ValueError, match="not running"):
            a.end(f"kimi:{SID}")
    finally:
        if p.poll() is None:
            p.kill()


def test_close_refuses_a_process_with_two_sessions_or_not_kimi(home, khome, me, monkeypatch):
    killed = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append(sig) if sig else None)
    rec("start", START, me)
    rec("start", {**START, "session_id": "session_two"}, me)
    assert [s.closable for s in KimiAdapter(home).sessions()] == [False, False]
    with pytest.raises(ValueError, match="more than one session"):
        KimiAdapter(home).end(f"kimi:{SID}")
    rec("end", {**END, "session_id": "session_two"}, me)
    monkeypatch.setattr(kimi, "_comm", lambda pid: "node")
    with pytest.raises(ValueError, match="not a Kimi terminal"):
        KimiAdapter(home).end(f"kimi:{SID}")
    with pytest.raises(ValueError, match="not a Kimi session id"):
        KimiAdapter(home).end("kimi:../x")
    assert killed == []


# --- config and its undo ---------------------------------------------------------------------

KIMI_CONFIG = """default_model = "fake"
telemetry = false

[providers.fake]
type = "openai"
base_url = "http://127.0.0.1:1/v1"
api_key = "test"
"""


@pytest.mark.parametrize("before", [None, "", KIMI_CONFIG, KIMI_CONFIG.rstrip("\n"),
                                    KIMI_CONFIG + "\n\n"])
@pytest.mark.parametrize("mcp", [None, '{\n  "mcpServers": {\n    "other": {\n      "command": "x"\n    }\n  }\n}',
                                 "{}"])
def test_join_then_leave_restores_both_files_byte_for_byte(home, khome, monkeypatch, before, mcp):
    monkeypatch.setattr(kimi.shutil, "which", lambda name: None)
    if before is not None:
        (khome / "config.toml").write_text(before)
    if mcp is not None:
        (khome / "mcp.json").write_text(mcp)  # Kimi writes no final newline
    a = KimiAdapter(home, which=lambda name: None)
    assert len(a.configure("/opt/my tools/kaptyorka")) == 2
    toml = (khome / "config.toml").read_text()
    if tomllib:
        hooks = tomllib.loads(toml)["hooks"]
        assert [h["event"] for h in hooks] == [e for e, _ in kimi.EVENTS]
        assert hooks[3] == {"event": "Stop", "command": "'/opt/my tools/kaptyorka' hook kimi stop",
                            "timeout": kimi.HOOK_TIMEOUT_S}  # only fields Kimi accepts
    servers = json.loads((khome / "mcp.json").read_text())["mcpServers"]
    assert servers["kaptyorka"] == {"command": "/opt/my tools/kaptyorka", "args": ["mcp"],
                                    "deferred": False}
    assert kimi.configured(home)
    assert a.configure("/opt/my tools/kaptyorka") == []  # idempotent
    assert len(a.unconfigure()) == 2
    for name, was in (("config.toml", before), ("mcp.json", mcp)):
        f = khome / name
        assert (f.read_text() if f.exists() else None) == was, name
    assert a.unconfigure() == []
    assert not kimi.configured(home)


def test_a_new_path_replaces_the_block_and_kimi_s_own_edits_stay(home, khome):
    (khome / "config.toml").write_text(KIMI_CONFIG)
    a = KimiAdapter(home, which=lambda name: None)
    a.configure("/old/kaptyorka")
    # Kimi edits the file in place (`kimi provider remove`, /model): its lines change, ours stay
    text = (khome / "config.toml").read_text().replace('default_model = "fake"', 'default_model = "k2"')
    (khome / "config.toml").write_text(text)
    assert a.install_hub("/new/kaptyorka") == [f"Kimi: kaptyorka hooks added to {khome / 'config.toml'}"]
    text = (khome / "config.toml").read_text()
    assert "/old/" not in text and text.count("[[hooks]]") == len(kimi.EVENTS)
    a.unconfigure()
    assert (khome / "config.toml").read_text() == KIMI_CONFIG.replace('"fake"\ntel', '"k2"\ntel', 1)


def test_our_hooks_are_removed_even_without_the_markers(home, khome):
    text = (KIMI_CONFIG + '\n[[hooks]]\nevent = "Stop"\ncommand = "/x/kaptyorka hook kimi stop"\n'
            'timeout = 10\n\n[[hooks]]\nevent = "Stop"\ncommand = "notify-send done"\n')
    (khome / "config.toml").write_text(text)
    assert KimiAdapter(home).unconfigure()[0].startswith("Kimi: kaptyorka hooks removed")
    left = (khome / "config.toml").read_text()
    assert "kaptyorka" not in left and 'command = "notify-send done"' in left


def test_a_hooks_key_of_its_own_is_left_alone(home, khome):
    (khome / "config.toml").write_text('hooks = []\n')
    logs = []
    assert KimiAdapter(home, log=logs.append, which=lambda n: None).install_hub("/k/kaptyorka") == []
    assert "sets `hooks =`" in logs[0] and (khome / "config.toml").read_text() == "hooks = []\n"


def test_kimi_code_home_is_honoured(home, tmp_path, monkeypatch):
    other = tmp_path / "box-kimi"
    monkeypatch.setenv("KIMI_CODE_HOME", str(other))
    KimiAdapter(home, which=lambda n: None).configure("/k/kaptyorka")
    assert (other / "config.toml").exists() and (other / "mcp.json").exists()
    assert not (home / ".kimi-code").exists()


def test_the_old_python_kimi_cli_is_refused(home, tmp_path, monkeypatch):
    exe = tmp_path / "bin" / "kimi"
    exe.parent.mkdir()
    exe.write_text("#!/home/u/.local/share/uv/tools/kimi-cli/bin/python\nimport sys\n")
    exe.chmod(0o755)
    logs = []
    a = KimiAdapter(home, log=logs.append, which=lambda n: str(exe))
    assert a.configure("/k/kaptyorka") == [] and "old Python Kimi CLI" in logs[0]
    assert not (home / ".kimi-code").exists()
    node = tmp_path / "bin" / "kimi2"
    node.write_text("#!/usr/bin/env node\n")
    assert not kimi.legacy(lambda n: str(node), home)
    assert not kimi.legacy(lambda n: None, home)
    (home / ".kimi").mkdir()
    assert kimi.legacy(lambda n: None, home)  # only the old one's data


def test_logged_in_from_the_file_or_an_api_key_never_reading_the_token(home, khome):
    a = KimiAdapter(home)
    assert a.logged_in(None) is None
    (khome / "config.toml").write_text(KIMI_CONFIG)
    assert a.logged_in(None) is True
    (khome / "config.toml").write_text("")
    cred = khome / "credentials" / "kimi-code.json"
    cred.parent.mkdir()
    cred.write_text("")
    cred.chmod(0)  # only looked at
    assert a.logged_in(None) is True


# --- the hooks' hub answers ---------------------------------------------------------------------

def join(hub_url):
    paths.config_path().write_text(json.dumps({"hub": hub_url, "token": "T", "machine": "pc"}))


def _signal(hub, key):
    from helpers import call, run

    run(call(hub, {"key": key, "machine": "pc", "tool": "kimi", "project": "proj-a"}, "status",
              text="done"))


def run_hook(event, data, capsys):
    assert hook.main("kimi", event, json.dumps(data)) == 0
    out = capsys.readouterr().out.strip()
    return json.loads(out) if out else None


def test_the_stop_hook_delivers_what_waits_as_a_new_turn(hub, home, khome, me, monkeypatch, capsys):
    monkeypatch.setattr(kimi, "kimi_pid", me)
    join(hub.url)
    hub.store.project_register("proj-a", by="admin")
    run_hook("start", START, capsys)
    assert run_hook("stop", STOP, capsys) is None  # nothing waits: Kimi ends the turn
    _signal(hub, "codex:x1")
    hub.store.send("codex:x1", "pc/kimi/proj-a", "hello kimi")
    got = run_hook("stop", STOP, capsys)
    assert got["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "hello kimi" in got["hookSpecificOutput"]["permissionDecisionReason"]
    assert run_hook("stop", STOP, capsys) is None  # delivered once
    assert kimi.load_records()[SID]["state"] == "idle"


def test_a_subagent_s_stop_delivers_nothing(hub, home, khome, me, monkeypatch, capsys):
    monkeypatch.setattr(kimi, "kimi_pid", me)
    join(hub.url)
    hub.store.project_register("proj-a", by="admin")
    run_hook("start", START, capsys)
    run_hook("prompt", PROMPT, capsys)  # the session is on the hub
    run_hook("turn", TURN, capsys)
    run_hook("turn", SUB_TURN, capsys)
    _signal(hub, "codex:x1")
    hub.store.send("codex:x1", "pc/kimi/proj-a", "for the session")
    assert run_hook("stop", SUB_STOP, capsys) is None  # never into the subagent
    got = run_hook("stop", MAIN_STOP, capsys)
    assert "for the session" in got["hookSpecificOutput"]["permissionDecisionReason"]


def test_the_first_prompt_brings_the_start_brief_once(hub, home, khome, me, monkeypatch, capsys):
    monkeypatch.setattr(kimi, "kimi_pid", me)
    join(hub.url)
    hub.store.project_register("proj-a", by="admin")
    assert run_hook("start", START, capsys) is None  # Kimi does not use its output
    first = run_hook("prompt", PROMPT, capsys)
    assert first["message"].startswith("Hub: ON for proj-a\n") and "\nYou are `pc/kimi/proj-a`" in first["message"]
    assert run_hook("prompt", PROMPT, capsys) is None  # nothing new for later prompts


def test_hub_typed_in_kimi_is_answered_without_blocking_the_prompt(hub, home, khome, me,
                                                                   monkeypatch, capsys):
    """A blocked prompt leaves Kimi 2.8.1's TUI stuck, so /hub never blocks."""
    monkeypatch.setattr(kimi, "kimi_pid", me)
    join(hub.url)
    seen = []

    def run(argv, **kw):
        seen.append((argv[1:], kw["env"]["KAPTYORKA_SESSION_KEY"]))
        return subprocess.CompletedProcess(argv, 0, "kaptyorka: this session is off the hub\n", "")
    run_hook("start", START, capsys)
    kimi.mark(SID, guided=True)
    assert hook.main("kimi", "prompt", json.dumps(
        {**PROMPT, "prompt": [{"type": "text", "text": "/hub off"}]}), run=run) == 0
    got = json.loads(capsys.readouterr().out)
    assert set(got) == {"message"} and got["message"].startswith("kaptyorka: this session is off the hub")
    assert seen == [(["hub", "off"], f"kimi:{SID}")]


def test_the_hooks_are_silent_without_a_hub_and_still_keep_the_record(home, khome, me,
                                                                      monkeypatch, capsys):
    monkeypatch.setattr(kimi, "kimi_pid", me)
    for event, data in (("start", START), ("prompt", PROMPT), ("turn", TURN), ("stop", STOP)):
        assert run_hook(event, data, capsys) is None
    assert only(KimiAdapter(home)).activity == "idle"
    assert hook.main("kimi", "stop", "not json") == 0 and capsys.readouterr().out == ""


# --- compat probes ---------------------------------------------------------------------------

def test_compat_probes_read_a_sound_kimi(home, khome, me):
    from kaptyorka import compat

    ctx = compat.Ctx(home=home, run=None, versions={"kimi": "2.8.1"})
    ids = ("kimi.version", "kimi.process", "kimi.lock", "kimi.state", "kimi.wire")
    assert {i: compat.probe(compat.BY_ID[i], ctx)[0] for i in ids} == {
        "kimi.version": "ok", "kimi.process": "unknown", "kimi.lock": "unknown",
        "kimi.state": "unknown", "kimi.wire": "unknown"}  # no session: no evidence
    rec("start", START, me)
    session_folder(khome)
    lock = kimi.lock_file(khome, SID)
    lock.parent.mkdir(parents=True)
    lock.write_text(json.dumps({"version": 1, "token": "1:x", "pid": 1, "hostname": "h",
                                "startedAt": 1, "clientIdentity": "kimi_code_cli",
                                "clientDisplayName": "Kimi Code CLI"}))  # as 2.8.1 writes it
    assert {i: compat.probe(compat.BY_ID[i], ctx)[0] for i in ids} == dict.fromkeys(ids, "ok")


def test_compat_probes_name_what_changed(home, khome, me, monkeypatch):
    from kaptyorka import compat

    ctx = compat.Ctx(home=home, run=None, versions={"kimi": "Kimi Code v3"})
    rec("start", START, me)
    d = session_folder(khome, state={k: v for k, v in STATE.items() if k != "title"})
    (d / "agents" / "main" / "wire.jsonl").unlink()
    lock = kimi.lock_file(khome, SID)
    lock.parent.mkdir(parents=True)
    lock.write_text(json.dumps({"owner": 1}))
    monkeypatch.setattr(kimi, "_comm", lambda pid: "node")
    monkeypatch.setattr(kimi, "proven", lambda r: True)
    got = {i: compat.probe(compat.BY_ID[i], ctx)[0] for i in
           ("kimi.version", "kimi.process", "kimi.lock", "kimi.state", "kimi.wire")}
    assert set(got.values()) == {"broken"}, got


def test_the_mcp_note_survives_the_bridge_s_pruning(home, khome, me):
    (khome / "mcp.json").write_text('{"mcpServers": {}}')
    a = KimiAdapter(home, which=lambda n: None)
    a.configure("/k/kaptyorka")
    rec("start", START, me)
    a.sessions()  # the bridge reads (and prunes) the records
    a.unconfigure()
    assert (khome / "mcp.json").read_text() == '{"mcpServers": {}}'
