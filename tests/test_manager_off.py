"""The manager switched off (`kaptyorka start --no-manager`): every session, box chat and page
knows it at once, nothing waits for it or is queued to it, the hub passes on what the manager
would have, and `--manager` brings all of it back."""
import json
from types import SimpleNamespace

import pytest
from conftest import start_hub
from helpers import call, call_error, person, run
from test_hub_box import CHAT, certs, report, w  # noqa: F401 (fixtures)
from test_hub_box import call as box_call
from test_hub_manager import HEAVY, OTHER_FOLDER, ask, clock, hub, in_use_setup  # noqa: F401
from test_hub_workers import heartbeat

from kaptyorka import http, overnight
from kaptyorka.brief import MANAGER_OFF
from kaptyorka.hub import ASK_MANAGER
from kaptyorka.identity import Identity
from kaptyorka.manager import ManagerStore
from kaptyorka.store import OFF_LINE, OFF_ROUTE, ONLINE_S, UNREACHABLE_OFF, Store, session_id

IDENTS = {"alice": ("a1", "box-1", "proj-a"), "bob": ("b1", "box-2", "proj-b"),
          "boss": ("x1", "box-3", "proj-x"), "manager": ("m1", "box-3", "manager")}


@pytest.fixture
def t(hub, clock):
    """alice and bob (members), the admin boss and the manager, one session each; the
    manager's session (labelled manager) went away when the switch went off."""
    s = hub.store
    tokens, ids = {}, {}
    for name, role in (("alice", "member"), ("bob", "member"), ("boss", "admin"),
                       ("manager", "manager")):
        ids[name], tokens[name] = person(s, name, role)

    def ident(who):
        key, machine, project = IDENTS[who]
        return {"key": key, "machine": machine, "tool": "codex", "project": project}

    def client(who):
        return SimpleNamespace(url=hub.url, token=tokens[who])

    def tool(who, tool_name, **args):
        return run(call(client(who), ident(who), tool_name, **args))

    def err(who, tool_name, **args):
        return call_error(client(who), ident(who), tool_name, **args)

    for who in IDENTS:
        tool(who, "who")
    with s.lock:
        s.db.execute("UPDATE agents SET label='manager' WHERE key='m1'")
    clock[0] += ONLINE_S + 1
    for who in ("alice", "bob", "boss"):
        tool(who, "who")
    return SimpleNamespace(hub=hub, s=s, clock=clock, tokens=tokens, ids=ids, tool=tool, err=err,
                           ident=ident, client=client)


def to_manager(t):
    with t.s.lock:
        return t.s.db.execute("SELECT COUNT(*) FROM messages WHERE to_key='m1'").fetchone()[0]


def page(t, who, path, body):
    return http.request("POST", t.hub.url + path, t.tokens[who], body)


def manager_back(t):
    """The manager's session reports again (the switch on, or a session still running)."""
    t.tool("manager", "who")


# ---------- the refusal: one clear line, at once, nothing queued ----------

def test_a_member_and_an_admin_session_are_refused_by_every_name_of_the_manager(t):
    full = t.s.agent("m1").name
    for who in ("alice", "boss"):
        for to in ("manager", "Manager", full, session_id("m1")):
            assert t.err(who, "send", to=to, text="hi").endswith(OFF_LINE), (who, to)
    assert t.err("boss", "reach", sender="manager", target="a1").endswith(OFF_LINE)
    assert to_manager(t) == 0  # never queued for a session that will not run again


def test_the_page_is_refused_with_the_same_line(t):
    assert page(t, "alice", "/api/send", {"to": "manager", "text": "hi"}) == (400, OFF_LINE)
    assert to_manager(t) == 0


def test_routing_refusals_point_to_door_request_not_the_manager(t):
    said = t.err("alice", "send", to=session_id("b1"), text="hi")
    assert said.endswith(UNREACHABLE_OFF.format(to=session_id("b1")))
    assert "message the manager" not in said
    assert t.err("alice", "request_access", kind="session", target="b1").endswith(OFF_LINE)
    assert t.err("alice", "knock", to="bob", about="a word?").endswith(OFF_LINE)


@pytest.mark.team_only
def test_a_box_chat_is_refused_with_the_same_line(w):
    report(w)
    got = box_call(w, "send", {"chat": CHAT, "project": "proj-a", "to": "manager", "text": "hi"})
    assert not got["ok"] and got["hub_said"] == OFF_LINE
    brief = box_call(w, "brief", {"chat": CHAT, "project": "proj-a"})
    assert brief["result"]["text"].startswith(MANAGER_OFF)


# ---------- the indicators: who() and the brief ----------

def brief(t, who):
    key, machine, project = IDENTS[who]
    h = Identity(key, machine, "codex", project).headers()
    status, body = http.request("GET", f"{t.hub.url}/api/brief?event=start", t.tokens[who],
                                headers=h)
    assert status == 200
    return body


def test_who_and_the_brief_say_switched_off_and_stop_when_it_is_back(t):
    rows = t.tool("alice", "who")
    off = [r for r in rows if r["person"] == "manager"]
    assert off == [{"name": "manager", "person": "manager", "online": False, "you": False,
                    "status": "switched off: " + OFF_ROUTE}]
    assert brief(t, "alice").startswith(MANAGER_OFF)
    manager_back(t)
    t.hub.mm.set_enabled(True, "test")
    assert not any(r.get("status", "").startswith("switched off") for r in t.tool("alice", "who"))
    t.clock[0] += 11  # past the brief's cache
    assert MANAGER_OFF not in brief(t, "alice")
    assert t.tool("alice", "send", to="manager", text="hi") == "sent to 1 session"


# ---------- the page: no dead chat, and a door can be asked for ----------

def test_the_page_files_a_door_request_while_off_and_the_admin_decides(t):
    status, out = page(t, "alice", "/api/connects", {"to": session_id("b1"), "from": "page",
                                                      "why": "review my api"})
    assert status == 200 and out["kind"] == "filed"
    with t.s.lock:
        told = [r["text"] for r in t.s.db.execute("SELECT text FROM messages WHERE to_key='x1'")]
    assert any(f"Door request #{out['id']}: alice's page and" in x for x in told)
    assert t.tool("boss", "door_decide", request_id=out["id"], how="sessions") \
        == f"door request #{out['id']}: allowed (sessions)"
    assert page(t, "alice", "/api/send", {"to": session_id("b1"), "text": "hi"})[0] == 200
    manager_back(t)  # on again: the page asks the manager, as before
    assert page(t, "alice", "/api/connects", {"to": session_id("b1"), "from": "page",
                                              "why": "x"}) == (400, ASK_MANAGER)


def test_the_page_gives_a_member_no_manager_chat_while_off():
    from test_page_people import page_html
    html = page_html()
    assert 'var mgrOff = !admin && ms === "off";' in html
    assert "if (!mgrOff) list.push({ key: \"mgr\"," in html
    assert '<option value="session" id="ask-door" hidden>a door to a session</option>' in html
    assert 'api("/api/connects", { to: target, from: "page"' in html


# ---------- who takes over ----------

def test_admins_may_resume_and_members_still_may_not(t):
    assert "no ended session named gone-1" in t.err("boss", "resume_session", name="gone-1")
    assert t.err("alice", "resume_session", name="gone-1").endswith(
        "only the manager or an admin resumes sessions")


def test_lost_reminders_and_clashes_reach_the_admin_and_the_person_once(t):
    now = t.clock[0]
    t.s.project_register("proj-x", by="test")
    t.s.request_access(t.ids["alice"], "project", "proj-x", "need it")
    with t.s.lock:
        t.s.db.execute("INSERT INTO proposals (person_id, session_key, text, evidence, status,"
                       " time) VALUES (?,?,?,?,?,?)",
                       (t.ids["alice"], "a1", "always lint", "ev", "open", now - 90000))
        t.s.db.execute("UPDATE requests SET created=?", (now - 90000,))
    h = Identity("a1", "box-1", "claude-code", "proj-a").headers()
    status, said = http.request("POST", t.hub.url + "/api/overnight", t.tokens["alice"],
                                {"kind": "clash", "scope": "project", "rule": "No pushes",
                                 "class": "git"}, headers=h)
    assert (status, said) == (200, {"ok": True, "manager": False})
    t.hub.tick()
    t.hub.tick()  # once each
    with t.s.lock:
        rows = t.s.db.execute("SELECT to_key, text FROM messages").fetchall()
    admin = [r["text"] for r in rows if r["to_key"] == "x1"]
    assert sum(x.startswith("Proposal from alice has waited a day: always lint.") for x in admin) == 1
    assert sum(x.startswith("Access request from alice has waited a day: project proj-x")
               for x in admin) == 1
    assert [r["text"] for r in rows if r["to_key"] == "web:alice"] == [
        f"Overnight in proj-a: Your overnight task allowed {overnight.LABEL['git']}, but the"
        " project rule 'No pushes' forbids it, so the session skipped it."]
    assert to_manager(t) == 0
    # back on: the manager is not told these again (the same push keys)
    for key in ("remind:proposal:1", "remind:request:1"):
        assert t.hub.mm.pushed(key)


def test_overnight_clash_says_where_it_went(monkeypatch):
    monkeypatch.setattr(overnight, "state", lambda sid: {"team": True})
    monkeypatch.setattr(overnight, "note", lambda *a: None)

    def clash(answer):
        return overnight.clash("s", "team", "r", "git", post=lambda st, b: answer)
    assert clash({"ok": True, "manager": False}) == "kaptyorka: clash noted and sent to your page"
    assert clash({"ok": True}) == "kaptyorka: clash noted and sent to the manager"
    assert clash(True) == "kaptyorka: clash noted and sent to the manager"
    assert clash(False) == "kaptyorka: clash noted"


def test_a_team_sessions_usage_limit_reaches_the_admins(t):
    s = t.s
    s.project_register("proj-a", by="test")
    jet, _ = s.team_machine_add("jet-1", "test")
    jtoken, _ = s.invite_redeem(s.invite_create(jet), "jet-1", host="jet-1", os_user="u")
    assert heartbeat(t.hub, jtoken, "jet-1", sessions=[{"key": "claude:jet", "tool": "claude-code",
                                                        "project": "proj-a", "cwd": "/w"}])[0] == 200
    h = Identity("claude:jet", "jet-1", "claude-code", "proj-a", "/w").headers()
    body = {"kind": "failure", "error": "rate_limit", "resets_at": t.clock[0] + 3600}
    for _ in range(2):
        assert http.request("POST", t.hub.url + "/api/session-event", jtoken, body,
                            headers=h)[0] == 200
    with s.lock:
        told = [r["text"] for r in s.db.execute("SELECT text FROM messages WHERE to_key='x1'")]
    name = s.agent("claude:jet").name
    assert sum(f"resume_session(\"{name}\")" in x for x in told) == 1


def test_a_worker_on_a_busy_machine_starts_with_a_note(hub):
    _, _, bob = in_use_setup(hub, OTHER_FOLDER, HEAVY)
    out = ask(hub, bob)
    assert out.startswith("starting `proj-a-w1`") and out.endswith(
        "; note: alice is using box-1 heavily")
    assert hub.mm.request(1) is None


# ---------- the switch ----------

def test_off_revokes_the_managers_token_and_on_issues_a_new_one(hub, clock):
    hub.mm.set_enabled(True, "test")
    hub.tick()
    first = json.loads(hub.config.read_text())["token"]
    assert hub.store.authenticate(first) is not None
    hub.mm.set_enabled(False, "test")
    assert hub.store.authenticate(first) is None  # a hand-run session there gets nowhere
    hub.tick()
    assert hub.store.authenticate(first) is None
    hub.mm.set_enabled(True, "test")
    hub.tick()
    second = json.loads(hub.config.read_text())["token"]
    assert second != first and hub.store.authenticate(second).role == "manager"
    assert not hub.store.manager_off()


def test_a_hub_started_off_revokes_a_token_an_older_hub_left(tmp_path, monkeypatch):
    monkeypatch.setenv("KAPTYORKA_HOME", str(tmp_path / "kh"))
    store = Store(tmp_path / "hub.db", legacy_token="T")
    mm = ManagerStore(store)
    token = mm.ensure_account("box-1", "test")
    mm._set("manager_enabled", "0")  # an older hub switched it off and kept the token
    assert store.authenticate(token) is not None
    stop = start_hub(store)
    try:
        stop.app.state.tick()
        assert store.authenticate(token) is None
    finally:
        stop()
        store.close()
