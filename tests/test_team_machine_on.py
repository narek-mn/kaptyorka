"""A team machine (a shared team account) puts every session on the hub by itself, in any
folder and any tool, as a regular session: its folder's project, path, git facts and its own
name, as a session in a team project's folder. /hub off still takes one session off. Personal
machines are unchanged: a personal folder never reaches the hub, by any path."""
import json
import time
from urllib.parse import unquote

import pytest

from kaptyorka import bridge as bridge_mod
from kaptyorka import guide, hook, http, hubstate, offhub, paths
from kaptyorka.adapters.base import Session
from kaptyorka.bridge import Bridge
from kaptyorka.store import session_id as handle_of
from test_bridge import FakeAdapter
from test_team_only import Answers, quiet  # noqa: F401  (quiet is a fixture)

pytestmark = pytest.mark.team_only
CFG = {"hub": "http://h", "token": "t", "machine": "lab-1"}


@pytest.fixture
def lab(home):
    paths.save_config(dict(CFG))
    offhub.save_team({"proj-a"}, set(), shared=True)
    return home


@pytest.fixture
def laptop(home):
    paths.save_config(dict(CFG))
    offhub.save_team({"proj-a"}, set())
    return home


def test_the_bridge_keeps_what_the_hub_says_about_the_account(home, quiet, monkeypatch):  # noqa: F811
    hub = Answers(monkeypatch, {"team": ["proj-a"], "keep": [], "projects": [], "shared": True})
    b = Bridge(dict(CFG), [FakeAdapter(sessions=[])], bridge_mod.log)
    b.heartbeat()
    assert offhub.shared_machine() is True
    hub.reply = {**hub.reply, "shared": False}
    b.heartbeat()
    assert offhub.shared_machine() is False


def test_every_session_on_a_team_machine_may_send(lab):
    for key in ("claude:s1", "opencode:ses_a", "codex:t1", "cursor:lab-1:/w/diary"):
        assert offhub.personal("diary", "/w/diary", key) == ""


def test_a_personal_machine_is_unchanged(laptop):
    assert offhub.personal("diary", "/w/diary", "codex:t1") == paths.NOT_TEAM


def test_no_team_list_yet_keeps_every_folder_off(home):
    paths.save_config(dict(CFG))
    offhub.save_team(None, set(), shared=True)  # an older hub: no list
    assert offhub.personal("diary", "/w/diary", "codex:t1") == paths.NO_TEAM_LIST


def test_the_bridge_reports_them_as_regular_sessions(lab, quiet, monkeypatch):  # noqa: F811
    hub = Answers(monkeypatch, {"team": ["proj-a"], "keep": [], "projects": ["proj-a"],
                                "shared": True})
    offhub.switch_key("opencode:ses_off", True)  # /hub off in this one session
    task = {"id": "bq1", "silent_s": 2100.0, "command": "pytest /w/diary/tests"}
    adapters = [FakeAdapter("opencode", "opencode", [
        Session("opencode:ses_a", "opencode", "diary", cwd="/w/diary", title="Plan the week",
                tasks=[dict(task)]),
        Session("opencode:ses_off", "opencode", "diary", cwd="/w/diary"),
        Session("opencode:ses_t", "opencode", "proj-a", cwd="/w/proj-a")])]
    Bridge(dict(CFG), adapters, bridge_mod.log).heartbeat()
    body = hub.bodies[-1]
    got = {s["key"]: s for s in body["sessions"]}
    assert sorted(got) == ["opencode:ses_a", "opencode:ses_t"]
    a = got["opencode:ses_a"]
    assert (a["project"], a["cwd"], a["label"], a["title"]) == ("diary", "/w/diary", "",
                                                                "Plan the week")
    assert a["tasks"] == [task]  # as a team folder's session sends it
    assert got["opencode:ses_t"]["project"] == "proj-a"


def test_the_bridge_waits_for_the_hubs_list(home, quiet, monkeypatch):  # noqa: F811
    """Until the hub's team list arrives, a team machine reports nothing new."""
    paths.save_config(dict(CFG))
    offhub.save_team(None, set(), shared=True)
    hub = Answers(monkeypatch, {"keep": [], "shared": True})  # an older hub: no team list
    adapters = [FakeAdapter("codex", "codex", [Session("codex:a", "codex", "diary", cwd="/w/diary")])]
    Bridge(dict(CFG), adapters, bridge_mod.log).heartbeat()
    assert hub.bodies[-1]["sessions"] == []


def test_hub_off_takes_one_session_off_and_on_brings_it_back(lab, monkeypatch):
    monkeypatch.setattr(http, "request", lambda *a, **k: (204, None))
    env = {offhub.OPENCODE_SESSION: "ses_a"}
    code, line = offhub.command([], env, cwd="/w/diary")
    assert code == 0 and line.startswith("this session is on the hub. Project diary")
    assert "team machine" in line and "coordinator" not in line
    code, line = offhub.command(["off"], env, cwd="/w/diary")
    assert code == 0 and "now off the hub" in line and offhub.kept_off("opencode:ses_a")
    assert offhub.command([], env, cwd="/w/diary")[1].startswith("this session is off the hub")
    assert not offhub.kept_off("opencode:ses_new")  # the next session starts on again
    code, line = offhub.command(["on"], env, cwd="/w/diary")
    assert code == 0 and "back on the hub" in line


def test_hub_team_is_gone(lab):
    env = {offhub.OPENCODE_SESSION: "ses_a"}
    for words in (["team"], ["team", "proj-a"], ["team", "off"]):
        code, line = offhub.command(words, env, cwd="/w/diary")
        assert code == 1 and line.startswith("use /hub, /hub on, /hub off") and "team" not in line


def test_hub_state_says_on_for_a_team_machine_session_in_any_folder(lab, monkeypatch):
    key = "opencode:ses_a"
    (paths.home() / hubstate.CACHE).write_text(json.dumps(
        {"at": time.time(), "ok": True, "ids": [handle_of(key)]}))
    assert hubstate.state(key, "/w/diary", spawn=lambda: None) == "on"
    offhub.save_team({"proj-a"}, set())  # a personal machine: the folder keeps it off
    assert hubstate.state(key, "/w/diary", spawn=lambda: None) == "off"


def test_the_start_text_says_it_is_on_and_how_to_go_off(lab, monkeypatch):
    calls = []

    def request(method, url, token, **kw):
        calls.append((url, kw.get("headers") or {}))
        return 200, "TEAM BRIEF"
    monkeypatch.setattr(http, "request", request)
    out = json.loads(hook._run("codex", "start", json.dumps({"session_id": "t1", "cwd": "/w/diary"}),
                               run=lambda *a, **k: type("R", (), {"stdout": ""})()))
    text = out["hookSpecificOutput"]["additionalContext"]
    assert text.startswith("Hub: ON for diary\nTEAM BRIEF")
    assert "team machine" in text and "$hub off" in text and "this session" in text
    assert unquote(calls[0][1]["X-Kaptyorka-Project"]) == "diary"  # its folder's own project
    line = guide.on_hub("claude:s1")
    assert "team machine" in line and "/hub off" in line  # a team project's folder too


def test_the_stop_hook_sends_git_like_a_team_folder(lab, monkeypatch):
    calls = []
    monkeypatch.setattr(http, "request",
                        lambda *a, **k: calls.append((a, k)) or (200, {"decision": "ok"}))
    read = []
    monkeypatch.setattr(hook, "_git_query", lambda cwd, run, deadline: read.append(cwd) or "?b=1")
    hook._run("codex", "stop", json.dumps({"session_id": "s1", "cwd": "/w/diary"}),
              run=lambda *a, **k: None)
    assert read == ["/w/diary"]  # git is read for the done check, as in a team project's folder
    (_, url, *_), _ = calls[0]
    assert url == "http://h/api/done-check?b=1"
