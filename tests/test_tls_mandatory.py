"""Encryption is mandatory: no `kaptyorka tls off`, a new hub starts in "only", and a hub in
"both" closes plain http by itself once every machine moved. A fake openssl (conftest) and a
store in the test's temp folder; never the real ~/.kaptyorka."""
import json
import sys
import time
from unittest import mock

import pytest

from helpers import person
from kaptyorka import cli, paths, tls
from kaptyorka.store import Store
from kaptyorka.workers import WorkerStore


def run_cli(args) -> int:
    with mock.patch.object(sys, "argv", ["kaptyorka", *args]):
        try:
            cli.entry()
        except SystemExit as e:
            return e.code or 0
    return 0


def units(monkeypatch):
    """No real services; what was installed is recorded."""
    calls = []
    monkeypatch.setattr(cli.service, "is_active", lambda name, **kw: None)
    monkeypatch.setattr(cli.service, "restart", lambda name, **kw: calls.append(("restart", name)) or [])
    monkeypatch.setattr(cli.service, "install", lambda name, argv, **kw: calls.append(("install", name)) or [])
    monkeypatch.setattr(cli, "_outbound_ip", lambda: "10.0.0.1")
    monkeypatch.setattr(paths, "is_local_address", lambda h: h == "10.0.0.1")
    return calls


def test_tls_off_is_gone(home, capsys):
    assert run_cli(["tls", "off"]) == 2
    assert "invalid choice: 'off'" in capsys.readouterr().err


def test_a_new_hub_is_encrypted_from_its_first_start(monkeypatch, home, capsys):
    units(monkeypatch)
    assert run_cli(["start", "--new-hub", "--port", "9000"]) == 0
    st = tls.state()
    assert st["mode"] == "only" and st["use"] == "https" and st["port"] == 9001
    saved = json.loads((paths.home() / "hub.json").read_text())
    assert saved["port"] == 9000 and saved["tls"] == st  # kept by start's own write
    fp = tls.cert_fingerprint(tls.files()[0])
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "hub running: https://10.0.0.1:9001"
    assert out[1].startswith("open the page: https://10.0.0.1:9001/#t=")
    assert cli.TLS_OFF not in out
    # the first invite: https with the fingerprint
    base = tls.base_url("http", "10.0.0.1:9000")
    assert tls.invite_url(base, "abc") == f"https://10.0.0.1:9001/i/abc#sha256={fp}"
    cfg = paths.load_config()  # this machine pins its own hub
    assert cfg["hub"] == "https://10.0.0.1:9001" and cfg["hub_pins"] == [fp]
    # a restart keeps it, and does not make a new certificate
    assert run_cli(["start"]) == 0
    assert tls.state() == st and tls.cert_fingerprint(tls.files()[0]) == fp


def test_no_openssl_refuses_a_new_hub_and_writes_nothing(monkeypatch, home, capsys):
    calls = units(monkeypatch)
    monkeypatch.setattr(tls, "have_openssl", lambda: False)
    assert run_cli(["start", "--new-hub"]) == 1
    err = capsys.readouterr().err
    assert err.startswith("not started; nothing changed.") and "install openssl" in err
    assert calls == [] and list(paths.home().iterdir()) == []
    assert not paths.config_path().exists()


def test_an_old_hub_without_tls_still_starts_without_openssl(monkeypatch, home, capsys):
    calls = units(monkeypatch)
    monkeypatch.setattr(tls, "have_openssl", lambda: False)
    made = []
    monkeypatch.setattr(tls, "make_certificate", lambda *a, **k: made.append(a) or "")
    (paths.home() / "hub.json").write_text(json.dumps({"port": 8765, "host": None, "manager": True}))
    Store(paths.home() / "hub.db").close()
    assert run_cli(["start"]) == 0
    assert ("install", "kaptyorka-hub") in calls and made == []
    assert tls.state() == {"mode": "off"}  # no silent migration
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "hub started: http://10.0.0.1:8765" and out[-1] == cli.TLS_OFF
    # --new-hub on a hub that already has data changes nothing either
    assert run_cli(["start", "--new-hub"]) == 0
    assert tls.state() == {"mode": "off"} and made == []


@pytest.mark.parametrize("leftover", ["unit", "hub_json"])
def test_a_hub_without_data_is_new_whatever_is_left_over(monkeypatch, home, capsys, leftover):
    """A leftover hub unit, or a hub.json without hub.db: still a new hub, so never plain http
    on the LAN; and without openssl nothing is written."""
    calls = units(monkeypatch)
    if leftover == "unit":
        monkeypatch.setattr(cli, "_installed_hub_port", lambda: {"port": 9000})
        monkeypatch.setattr(cli.service, "is_active", lambda name, **kw: name == "kaptyorka-hub")
    else:
        (paths.home() / "hub.json").write_text(json.dumps({"port": 9000, "host": None, "manager": True}))
    before = sorted(p.name for p in paths.home().iterdir())
    monkeypatch.setattr(tls, "have_openssl", lambda: False)
    assert run_cli(["start"]) == 1 and "not started; nothing changed" in capsys.readouterr().err
    assert sorted(p.name for p in paths.home().iterdir()) == before and calls == []
    monkeypatch.setattr(tls, "have_openssl", lambda: True)
    assert run_cli(["start"]) == 0
    assert tls.state()["mode"] == "only" and tls.state()["port"] == 9001
    assert capsys.readouterr().out.splitlines()[0].endswith("https://10.0.0.1:9001")


# --- the hub moves to "only" by itself --------------------------------------------------

@pytest.fixture
def hub(home):
    """A hub in mode both (https used) with a (fake) certificate and no machines yet."""
    store = Store(paths.home() / "hub.db")
    (paths.home() / "hub.json").write_text(json.dumps({"port": 8765}))
    tls.make_certificate(["localhost"], ["127.0.0.1"])
    tls.save_state({"mode": "both", "use": "https", "port": 8766, "since": time.time()})
    yield store
    store.close()


def machine(store, name, scheme="https", pins=None, seen_ago=0.0):
    """A machine with a bridge, as its heartbeat leaves it: last seen, its connection facts."""
    pid, token = person(store, name)
    dev = store.authenticate(token).device_id
    with store.lock:
        store.db.execute("UPDATE devices SET host=?, os_user='u', bridge_seen=? WHERE id=?",
                         (f"box-{name}", store.clock() - seen_ago, dev))
    fp = tls.cert_fingerprint(tls.files()[0])
    WorkerStore(store).facts_seen(dev, {"host": f"box-{name}", "os_user": "u", "hub_tls": {
        "scheme": scheme, "pins": [fp[:16]] if pins is None else pins}}, {})


def test_every_machine_on_https_closes_plain_http_once(hub):
    machine(hub, "alice")
    machine(hub, "bob", seen_ago=3 * tls.ONLINE_S)  # offline, but moved
    told = tls.auto_only(hub)
    assert len(told) == 1 and "all 2 machines" in told[0]
    assert tls.state()["mode"] == "only"
    assert tls.auto_only(hub) == []  # once


def plain_device(store, name, legacy=False, used_ago=0.0):
    """A device used without a bridge (plain http): a CLI-only machine, or the shared token."""
    _, token = person(store, name)
    dev = store.authenticate(token).device_id
    with store.lock:
        store.db.execute("UPDATE devices SET legacy=?, host=?, last_used=? WHERE id=?",
                         (int(legacy), f"box-{name}", store.clock() - used_ago, dev))


@pytest.mark.parametrize("case", ["straggler", "offline_on_http", "rotation", "no_machines",
                                  "old_pin", "use_http", "shared_token", "no_bridge"])
def test_no_switch_while_anyone_could_be_cut_off(hub, case):
    if case != "no_machines":
        machine(hub, "alice")
    if case == "straggler":
        machine(hub, "bob", scheme="http")
    if case == "offline_on_http":
        machine(hub, "bob", scheme="http", seen_ago=30 * 86400)
    if case == "old_pin":
        machine(hub, "bob", pins=["0" * 16])
    if case == "rotation":
        tls.make_certificate(["localhost"], ["127.0.0.1"], next_=True)
    if case == "use_http":  # a hub moving its machines back (the old off's first stage)
        tls.save_state({**tls.state(), "use": "http"})
    if case == "shared_token":  # the 0.1 shared token, on and used within the hour
        plain_device(hub, "old", legacy=True)
    if case == "no_bridge":
        plain_device(hub, "cli")
    assert tls.auto_only(hub) == []
    assert tls.state()["mode"] == "both"


def test_plain_users_show_in_status_and_old_ones_do_not_block(hub):
    machine(hub, "alice")
    plain_device(hub, "cli")
    plain_device(hub, "gone", used_ago=2 * tls.ONLINE_S)  # not used lately: not counted
    plain_device(hub, "old", legacy=True)
    hub.set_legacy_enabled(False, "test")  # the shared token is off: it cannot be used
    plain_device(hub, "web")  # a GitLab browser sign-in, used just now: a browser, not a machine
    with hub.lock:
        dev = hub.db.execute("SELECT id, person_id FROM devices WHERE host='box-web'").fetchone()
        hub.db.execute("UPDATE devices SET expires=? WHERE id=?", (hub.clock() + 86400, dev[0]))
        hub.db.execute("INSERT INTO gitlab_sessions (device_id, person_id, gitlab_id, refresh, checked)"
                       " VALUES (?, ?, 1, 'r', ?)", (dev[0], dev[1], hub.clock()))
    out = []
    tls.admin("status", hub, log=out.append)
    assert "  box-cli (cli, no bridge): http" in out
    assert not any("gone" in x or "shared" in x or "web" in x for x in out)
    assert tls.auto_only(hub) == []
    with hub.lock:
        hub.db.execute("UPDATE devices SET last_used=? WHERE host='box-cli'", (hub.clock() - 2 * tls.ONLINE_S,))
    assert len(tls.auto_only(hub)) == 1 and tls.state()["mode"] == "only"


def test_the_hub_tick_switches_and_tells_the_admins(hub):
    from kaptyorka.hub import build_app
    from kaptyorka.manager import ManagerStore

    ManagerStore(hub).set_enabled(False, "test")
    person(hub, "root", "admin")
    machine(hub, "alice")
    app = build_app(hub)
    app.state.tick()
    assert tls.state()["mode"] == "only"
    with hub.lock:
        sent = [r["text"] for r in hub.db.execute("SELECT text FROM messages WHERE to_key='web:root'")]
        logged = [r["detail"] for r in hub.db.execute("SELECT detail FROM log WHERE kind='tls'")]
    assert len(logged) == 1 and "closed plain http" in logged[0]
    assert any("closed plain http" in b for b in sent), sent


def test_tls_only_still_refuses_while_a_machine_is_on_http(hub):
    machine(hub, "alice", scheme="http")
    out = []
    assert tls.admin("only", hub, log=out.append) == 1 and "still on plain http: u@box-alice" in out[-1]
    assert tls.state()["mode"] == "both"
    assert tls.admin("only", hub, force=True, log=out.append) == 0
    assert tls.state()["mode"] == "only"
