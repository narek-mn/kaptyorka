"""The open team (settings row open_team, on by default): every team session sees and messages
every other one without doors. Personal folders and hidden team machines stay hidden, a name
must point at one person's session, a held message stays with its person, and send("all") is
unchanged. The door rules with it off are tests/test_privacy.py and the door tests."""
import pytest
from helpers import _client, call, call_error, person, run
from test_privacy import brief_text, client, feed, me, seen_by, team  # noqa: F401 (fixture)

from kaptyorka import http, paths
from kaptyorka import store as store_mod
from kaptyorka.hub import INSTRUCTIONS
from kaptyorka.secure import kap_helper
from kaptyorka.secure.kap_fence import SEND_RULE
from kaptyorka.store import OPEN_DOORS, KaptyorkaError, Principal, Store, session_id

from test_cli import entry_with_exit

EVERYONE = {"alice", "bob", "admin", "manager"}


def open_up(team, register=True):
    if register:
        team.store.project_register("proj-a", by="admin")
    team.store.set_auto_doors(True, "admin", "open_team")


def test_a_hub_with_no_row_is_open(tmp_path, monkeypatch):
    monkeypatch.setattr(store_mod, "OPEN_TEAM_DEFAULT", True)  # the real default
    s = Store(tmp_path / "hub.db")
    assert s.open_team() is True
    s.set_auto_doors(False, "admin", "open_team")
    assert s.open_team() is False
    assert s.log(1)[0]["detail"] == "open_team=off"
    s.close()


def test_members_see_and_message_each_other(team):
    open_up(team)
    assert seen_by(team, "alice") == (EVERYONE, EVERYONE)
    rows = {r["person"]: r for r in run(call(client(team, "alice"), me(team, "alice"), "who"))}
    assert (rows["bob"]["name"], rows["bob"]["project"]) == (team.names["bob"], "proj-a")
    assert team.names["bob"] in brief_text(team, "alice")
    a, b = client(team, "alice"), client(team, "bob")
    assert run(call(a, me(team, "alice"), "send", to=team.names["bob"], text="hi bob")) \
        == "sent to 1 session"
    assert run(call(b, me(team, "bob"), "send", to=team.names["alice"], text="hi alice")) \
        == "sent to 1 session"
    assert [m.text for m in team.store.inbox(team.keys["bob"])] == ["hi bob"]
    assert [m.text for m in team.store.inbox(team.keys["alice"])] == ["hi alice"]
    agents = {r["person"]: r for r in feed(team, "alice")["agents"]}
    assert agents["bob"]["project"] == "proj-a" and agents["bob"]["writable"] is True
    # switched off: the door rules again
    team.store.set_auto_doors(False, "admin", "open_team")
    assert seen_by(team, "alice") == ({"alice", "manager"},) * 2
    team.store.set_auto_doors(True, "admin", "open_team")
    assert http.request("POST", team.hub.url + "/api/send", team.tokens["alice"],
                        {"to": team.names["bob"], "text": "from the page"}) == (200, {"sent": 1})


def test_personal_folders_stay_hidden(team):
    open_up(team, register=False)  # proj-a is nobody's registered project: a personal folder
    assert seen_by(team, "alice") == ({"alice", "manager"},) * 2
    err = call_error(client(team, "alice"), me(team, "alice"), "send", to=team.names["bob"], text="x")
    assert err.endswith(f"no session named {team.names['bob']} that you can reach; check who() and"
                        " ask your person which session they mean")
    s = team.store
    s.project_register("proj-a", by="admin")
    s.heartbeat("box-1", [{"key": team.keys["bob"], "tool": "codex", "project": "proj-a",
                           "label": "bob-desk"},
                          {"key": "k:bob-own", "tool": "codex", "project": "scratch"}],
                principal=s.authenticate(team.tokens["bob"]))
    own = s.agent("k:bob-own").name
    _, in_who = seen_by(team, "alice")
    names = {r["name"] for r in run(call(client(team, "alice"), me(team, "alice"), "who"))}
    assert team.names["bob"] in names and own not in names and "bob" in in_who
    for to in (own, session_id("k:bob-own")):
        with pytest.raises(KaptyorkaError, match="that you can reach"):
            s.send(team.keys["alice"], to, "x")
    assert own not in repr(feed(team, "alice")) and own not in brief_text(team, "alice")


def test_hidden_team_machine_stays_hidden(tmp_path):
    store = Store(tmp_path / "hub.db")
    store.set_auto_doors(True, "alice", "open_team")
    person(store, "alice", "admin")
    bob, _ = person(store, "bob")
    store.project_register("proj-a", by="alice")
    pid, code = store.team_machine_add("jet-1", "alice")
    token, _ = store.invite_redeem(code, "jet-1", host="jet-1", os_user="nvidia")
    jet = store.authenticate(token)
    store.heartbeat("jet-1", [], principal=jet)
    store.seen("t-a", "jet-1", "claude", "proj-a", principal=jet)
    bp = Principal(bob, "bob", "member", 0, "laptop", False, False)
    store.seen("b-1", "box-1", "codex", "proj-a", principal=bp)

    def sees():
        return (store.listed(bob, "t-a", pid), store.listed(pid, "b-1", bob),
                store.may_message("b-1", "t-a"), store.may_message("t-a", "b-1"))
    assert sees() == (True, True, True, True)  # bob has no role in proj-a: open does it
    store.team_machine_set_visible("jet-1", "bob", False, "alice")
    assert sees() == (False, False, False, False)
    with pytest.raises(KaptyorkaError, match="that you can reach"):
        store.send("b-1", "jet-1/claude/proj-a", "x")
    store.close()


def test_a_label_of_two_people_is_refused_with_the_list(team):
    open_up(team)
    s = team.store
    s.heartbeat("box-1", [{"key": team.keys["bob"], "tool": "codex", "project": "proj-a",
                           "label": "desk"}], principal=s.authenticate(team.tokens["bob"]))
    s.heartbeat("box-1", [{"key": team.keys["admin"], "tool": "codex", "project": "proj-a",
                           "label": "desk"}], principal=s.authenticate(team.tokens["admin"]))
    err = call_error(client(team, "alice"), me(team, "alice"), "send", to="desk", text="x")
    for want in (team.names["bob"], team.names["admin"], session_id(team.keys["bob"]),
                 "bob", "admin", "box-1", "proj-a", "Ask your person which one"):
        assert want in err, want
    assert s.inbox(team.keys["bob"]) == [] and s.inbox(team.keys["admin"]) == []
    assert s.send(team.keys["alice"], session_id(team.keys["bob"]), "by id") == 1


def test_a_name_two_people_had_is_refused(team):
    """bob's session is online under a name alice's session had until a minute ago."""
    open_up(team)
    s = team.store
    taken = team.names["bob"]
    with s.lock:
        s.db.execute("INSERT INTO agents (key, name, machine, tool, project, person_id, last_seen)"
                     " VALUES ('k:alice-old', ?, 'box-1', 'codex', 'proj-a', ?, ?)",
                     (taken, team.ids["alice"], s.clock() - 60))
    with pytest.raises(KaptyorkaError) as e:
        s.send(team.keys["alice"], taken, "x")
    assert "more than one person" in str(e.value) and "alice" in str(e.value) \
        and "bob" in str(e.value)
    assert s.inbox(team.keys["bob"]) == []
    # with the switch off nothing changes: the online one, as before
    s.set_auto_doors(False, "admin", "open_team")
    s.open_door_group(team.ids["alice"], team.ids["bob"], "admin")
    assert s.send(team.keys["alice"], taken, "y") == 1


def test_a_held_message_stays_with_its_person(team):
    open_up(team)
    s = team.store
    bob_name = team.names["bob"]
    with s.lock:  # bob's session drops for a minute
        s.db.execute("UPDATE agents SET last_seen=? WHERE key=?", (s.clock() - 60, team.keys["bob"]))
    held = []
    assert s.send(team.keys["alice"], bob_name, "for bob", held=held) == 1 and held
    with s.lock:  # the admin's session now goes by that name
        s.db.execute("UPDATE agents SET name=? WHERE key=?", (bob_name, team.keys["admin"]))
    assert s.inbox(team.keys["admin"]) == []
    with s.lock:
        s.db.execute("UPDATE agents SET name='elsewhere' WHERE key=?", (team.keys["admin"],))
    s.heartbeat("box-1", [{"key": "k:bob-new", "tool": "codex", "project": "proj-a"}],
                principal=s.authenticate(team.tokens["bob"]))
    with s.lock:
        s.db.execute("UPDATE agents SET name=? WHERE key='k:bob-new'", (bob_name,))
    assert [m.text for m in s.inbox("k:bob-new")] == ["for bob"]


def test_send_all_reaches_what_it_did(team):
    open_up(team)
    s = team.store
    s.heartbeat("box-1", [{"key": team.keys["alice"], "tool": "codex", "project": "proj-a",
                           "label": "front"},
                          {"key": "k:alice2", "tool": "codex", "project": "proj-a"}],
                principal=s.authenticate(team.tokens["alice"]))
    assert s.send(team.keys["alice"], "all", "hi") == 1  # her other session only
    assert http.request("POST", team.hub.url + "/api/send", team.tokens["alice"],
                        {"to": "all", "text": "hi"}) == (200, {"sent": 2})  # the page: both hers
    assert s.inbox(team.keys["bob"]) == []
    s.open_door_group(team.ids["alice"], team.ids["bob"], "admin")
    assert s.send(team.keys["alice"], "all", "hi") == 2


def test_door_request_says_the_team_is_open(team):
    open_up(team)
    for who in ("alice", "manager"):
        assert run(call(client(team, who), me(team, who), "door_request", a="",
                        b=team.names["bob"], why="review")) == OPEN_DOORS
    with team.store.lock:
        assert team.store.db.execute("SELECT COUNT(*) FROM connects").fetchone()[0] == 0
    assert team.store.doors() == []


def test_the_switch_from_the_command_line(team, home, capsys):
    s = team.store
    paths.save_config({"hub": team.hub.url, "token": team.tokens["admin"], "machine": "pc"})
    assert entry_with_exit(["open-team"]) in (0, None)
    assert capsys.readouterr().out.strip() == "open team: off"
    assert entry_with_exit(["open-team", "on"]) in (0, None) and s.open_team() is True
    assert "open team: on" in capsys.readouterr().out
    assert entry_with_exit(["open-team"]) in (0, None)
    assert capsys.readouterr().out.strip() == "open team: on"
    assert entry_with_exit(["open-team", "off"]) in (0, None) and s.open_team() is False
    paths.save_config({"hub": team.hub.url, "token": team.tokens["alice"], "machine": "pc"})
    assert entry_with_exit(["open-team", "on"]) == 1 and s.open_team() is False


def test_the_sending_rule_is_told_everywhere(team):
    assert SEND_RULE in INSTRUCTIONS
    tools = {t.name: t.description for t in run(_client(team.hub, {}, lambda c: c.list_tools())).tools}
    assert SEND_RULE in tools["send"] and SEND_RULE in tools["who"]
    assert SEND_RULE in brief_text(team, "alice")
    box = {name: doc for name, doc, _ in kap_helper.TOOLS}
    assert SEND_RULE in box["send"] and SEND_RULE in box["who"]


def _talk(s, a, b, words):
    """Real work between two sessions (hub_groups: 4 messages each way over 20 minutes)."""
    with s.lock:
        for i in range(8):
            frm, to = (a, b) if i % 2 == 0 else (b, a)
            r = s.db.execute("SELECT * FROM agents WHERE key=?", (to,)).fetchone()
            f = s.db.execute("SELECT * FROM agents WHERE key=?", (frm,)).fetchone()
            s.db.execute("INSERT INTO messages (sender_key, sender_name, to_key, to_name, machine,"
                         " tool, project, text, created) VALUES (?,?,?,?,?,?,?,?,?)",
                         (frm, f["name"], to, r["name"], r["machine"], r["tool"], r["project"],
                          f"{words} part {i}, a real piece of the work", s.clock() - 1300 + i * 160))


def test_open_sweep_member_with_no_role(team):
    """Open team, proj-a registered and alice with no role in it: she sees bob's session and
    the team machine's, but no folder, nothing of proj-a's notes, and no conversation between
    other sessions (bob with the admin, two team machine sessions), in any GET route, read
    tool, the brief or the groups routes. A team machine hidden from her: nothing of it."""
    open_up(team)
    s, url, tok = team.store, team.hub.url, team.tokens["alice"]
    for who in ("alice", "bob", "admin", "manager"):
        cwd = f"/w/{who}"
        assert http.request("POST", url + "/bridge/heartbeat", team.tokens[who], {
            "machine": "box-1", "folders": {"proj-a": cwd},
            "sessions": [{"key": team.keys[who], "tool": "codex", "project": "proj-a",
                          "label": team.labels[who], "cwd": cwd}],
            "facts": {"host": "box-1", "os_user": who,
                      "git": {cwd: {"branch": f"br-{who}", "subject": "wip"}}}})[0] == 200
    jid, code = s.team_machine_add("jet-1", "admin")
    jtok, _ = s.invite_redeem(code, "jet-1", host="jet-1", os_user="nvidia")
    for key in ("t-a", "t-a2"):
        s.seen(key, "jet-1", "claude", "proj-a", principal=s.authenticate(jtok))
    s.grant_project("proj-a", team.ids["bob"], "write", "admin")
    s.notes_write(team.keys["bob"], "bob-plan", "bob-note-text", "proj-a")
    _talk(s, team.keys["bob"], team.keys["admin"], "bob-admin-secret")
    _talk(s, "t-a", "t-a2", "jet-secret")
    gids = [g["id"] for g in feed(team, "admin")["groups"]]
    assert len(gids) == 2

    def reads():
        out = []
        for path in ["/api/feed", "/api/machines", "/api/projects", "/api/projects/proj-a/activity",
                     "/api/knocks", "/api/me/access", "/api/workers", "/api/requests"] \
                + [f"/api/groups/{g}/messages" for g in gids]:
            out.append(repr(http.request("GET", url + path, tok)))
        a, ident_a = client(team, "alice"), me(team, "alice")
        for tool in ("who", "projects", "workers", "inbox"):
            out.append(repr(run(call(a, ident_a, tool))))
        run(call(client(team, "manager"), me(team, "manager"), "send", to=team.names["alice"],
                 text="x"))  # an unread message: a fresh brief
        out.append(brief_text(team, "alice"))
        return "\n".join(out)

    text = reads()
    assert team.names["bob"] in text and s.agent("t-a").name in text  # open: seen
    for secret in ("bob-admin-secret", "jet-secret", "bob-note-text", "bob-plan",
                   "/w/bob", "/w/admin"):
        assert secret not in text, secret
    with pytest.raises(RuntimeError):
        run(call(client(team, "alice"), me(team, "alice"), "notes_read", topic="bob-plan",
                 project="proj-a"))
    s.team_machine_set_visible("jet-1", "alice", False, "admin")
    text = reads()
    for word in ("jet-1", "jet-secret", session_id("t-a"), session_id("t-a2")):
        assert word not in text, word


def test_a_label_another_person_had_a_minute_ago_is_refused(team):
    """bob is online as "desk"; the admin's "desk" dropped 60 s ago: not bob's by default."""
    open_up(team)
    s = team.store
    for who in ("bob", "admin"):
        s.heartbeat("box-1", [{"key": team.keys[who], "tool": "codex", "project": "proj-a",
                               "label": "desk"}], principal=s.authenticate(team.tokens[who]))
    with s.lock:
        s.db.execute("UPDATE agents SET last_seen=? WHERE key=?", (s.clock() - 60, team.keys["admin"]))
    with pytest.raises(KaptyorkaError) as e:
        s.send(team.keys["alice"], "desk", "x")
    assert "more than one person" in str(e.value) and session_id(team.keys["bob"]) in str(e.value)
    assert s.inbox(team.keys["bob"]) == []
    assert s.send(team.keys["alice"], session_id(team.keys["bob"]), "by id") == 1
    with s.lock:  # one person's two sessions under one label: no question
        s.db.execute("UPDATE agents SET person_id=? WHERE key=?", (team.ids["bob"], team.keys["admin"]))
    assert s.send(team.keys["alice"], "desk", "y") == 1
