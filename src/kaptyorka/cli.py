import argparse
import getpass
import json
import os
import re
import secrets
import shutil
import select
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import quote

from kaptyorka import __version__, http, paths, service

def _token() -> str:
    p = paths.home() / "hub-token"
    if not p.exists():
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_urlsafe(24) + "\n")
    return p.read_text().strip()


def _outbound_ip() -> str:
    return paths.outbound_ip()


PAGE_LINK = "open the page: {url}/#t={token}  (keep this link private: it signs you in)"
MANAGER_NOTE = ("manager: starts by itself through this machine's bridge; if its first launch "
                "fails with \"does not trust\", run claude once in ~/.kaptyorka/manager and accept the prompt")


def _apply_manager(store, args) -> None:
    """Switch the manager off or on from the flags; logged only when it changes.
    Neither flag (a plain service start) leaves the stored switch alone."""
    from kaptyorka.manager import ManagerStore

    off, on = getattr(args, "no_manager", False), getattr(args, "manager", False)
    if not (off or on):
        return
    mm = ManagerStore(store)
    if mm.enabled() != on:
        mm.set_enabled(on, "hub")
    if on:
        mm.unblock()  # the admin has made Claude Code trust the folder


def _purge_personal(store) -> None:
    """At hub start: drop what an older hub kept from sessions outside the team projects."""
    from kaptyorka import admin_ops

    done = {k: n for k, n in admin_ops.purge_personal(store).items() if n}
    if done:
        print("kaptyorka: removed data of sessions outside the team projects: "
              + ", ".join(f"{n} {k}" for k, n in done.items()), file=sys.stderr, flush=True)


def _serve(args) -> int:
    token = _token()
    if args.foreground:
        from kaptyorka.hub import build_app
        from kaptyorka.retention import prune_loop
        from kaptyorka.store import Store

        store = Store(paths.home() / "hub.db", legacy_token=token)
        _apply_manager(store, args)
        stop = threading.Event()
        threading.Thread(target=prune_loop, args=(store, stop), daemon=True).start()
        app = build_app(store, manager_url=getattr(args, "manager_url", None)
                        or f"http://127.0.0.1:{args.port}")
        _purge_personal(store)
        from kaptyorka import tls

        # plain http, and https beside it (a new hub's from its first start; tls.py); open agent
        # streams must not hold up a stop
        tls.run(tls.servers(app, args.port, log_level="warning", timeout_graceful_shutdown=3))
        return 0
    was_running = service.is_active("kaptyorka-hub") is True
    exe = str(Path(sys.argv[0]).resolve())
    try:
        cmd = [exe, "serve", "--foreground", "--port", str(args.port)]
        if getattr(args, "no_manager", False):
            cmd.append("--no-manager")
        lines = service.install("kaptyorka-hub", cmd)
    except service.ServiceError as e:
        print(e, file=sys.stderr)
        return 1
    for line in lines:
        if not line.startswith("installed "):  # a unit file path means nothing to a newcomer
            print(line, file=sys.stderr)
    plain = f"http://{args.host or _outbound_ip()}:{args.port}"
    url = _public_url(args.host or _outbound_ip(), args.port)  # what people open
    admin = _admin_device(token)
    from kaptyorka.store import Store

    store = Store(paths.home() / "hub.db", legacy_token=token)
    try:
        _apply_manager(store, args)
    finally:
        store.close()
    cfg = paths.load_config()
    # on a hub moving with `kaptyorka tls on` this machine's own config stays on plain http:
    # its bridge moves it to https itself, with the pins, when the hub announces it (tls.follow)
    if not cfg.get("hub") or not cfg.get("token"):  # this machine joins as the admin
        from kaptyorka import tls

        # a new hub serves other addresses over https only: this machine pins it from the start
        fp = tls.cert_fingerprint(tls.files()[0]) if url.startswith("https://") else None
        paths.save_config({"hub": url, "token": admin, "machine": _default_name(),
                           "hub_pins": [fp], "hub_plain": plain} if fp else
                          {"hub": plain, "token": admin, "machine": _default_name()})
    elif cfg["hub"].rstrip("/") == getattr(args, "old_url", None) and cfg["hub"].rstrip("/") != plain:
        paths.save_config({**cfg, "hub": plain})  # this machine's own hub moved: follow it
        args.moved = True
    if getattr(args, "first_start", True):
        print(f"hub running: {url}")
        print(PAGE_LINK.format(url=url, token=admin))
        print("invite a teammate: kaptyorka invite <name>")
        print("set up the agent tools on this machine too: kaptyorka join")
        if not getattr(args, "no_manager", False):
            print(MANAGER_NOTE)
    else:
        print(f"hub {'restarted' if was_running else 'started'}: {url}")
        print(PAGE_LINK.format(url=url, token=admin))
    if not url.startswith("https://"):
        print(TLS_OFF)
    return 0


TLS_OFF = "tls: off; turn on encrypted connections once: kaptyorka tls on"

RECOVER = ("Lost every admin? On the hub machine run"
           " `kaptyorka people role <you> admin --hub-key`.")


def _admin_device(legacy_token: str) -> str:
    """The hub key: a device token (device `hub`) made on the first start for the admin and kept
    in ~/.kaptyorka/admin-token (0600), so the admin never depends on the shared token. It has
    admin rights whatever its person's role, so it is kept while its device is live; a new one
    is made for the oldest admin only when it is gone."""
    from kaptyorka.store import Store

    p = paths.home() / "admin-token"
    store = Store(paths.home() / "hub.db", legacy_token=legacy_token)
    try:
        saved = p.read_text().strip() if p.exists() else ""
        got = store.authenticate(saved) if saved else None
        if got is not None and not got.legacy:
            os.chmod(p, 0o600)  # one written by hand or by an older version
            return saved
        admin = next(x for x in store.people() if x["role"] == "admin")
        token = store.device_add(admin["id"], "hub")
    finally:
        store.close()
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)  # O_CREAT's mode applies only to a new file
    with os.fdopen(fd, "w") as f:
        f.write(token + "\n")
    return token


def _default_name() -> str:
    host = socket.gethostname().split(".")[0]
    try:
        return f"{getpass.getuser()}@{host}"
    except Exception:
        return host


def _installed_hub_port() -> dict:
    """The port of a hub unit installed by a version that did not write hub.json."""
    for unit in (Path.home() / ".config/systemd/user/kaptyorka-hub.service",
                 Path.home() / "Library/LaunchAgents/io.kaptyorka.kaptyorka-hub.plist"):
        try:
            m = re.search(r"--port(?:</string>)?\s*(?:<string>)?(\d+)", unit.read_text())
        except OSError:
            continue
        if m:
            return {"port": int(m.group(1))}
    return {}


def _start(args) -> int:
    """Run the hub here; with no flags, again with the port and host used last time."""
    saved_file = paths.home() / "hub.json"
    try:
        saved = json.loads(saved_file.read_text())
    except (OSError, ValueError):
        saved = _installed_hub_port()
    first = not saved_file.exists()
    hub_unit = service.is_active("kaptyorka-hub")
    cfg = paths.load_config()
    if cfg.get("hub") and cfg.get("token") and not paths.is_own_hub(cfg["hub"], saved):
        print(f"this machine is joined to the hub at {cfg['hub']}; a team has one hub. To really"
              " run a second, separate hub here: kaptyorka leave, then kaptyorka start --new-hub",
              file=sys.stderr)
        return 1
    # a team has one hub: a first start (no hub data here) never makes one without --new-hub,
    # and never asks either (an agent would answer the question)
    if first and not saved and hub_unit is None and not getattr(args, "new_hub", False) \
            and not (paths.home() / "hub.db").exists():
        print(NEW_HUB_NOTE, file=sys.stderr)
        return 1
    from kaptyorka import tls

    # a hub without data yet is new: encrypted from its first start, whatever a leftover unit
    # or hub.json says; openssl is checked before anything is written
    new_tls = not (paths.home() / "hub.db").exists() and not isinstance(saved.get("tls"), dict)
    if new_tls and not tls.have_openssl():
        print("not started; nothing changed. A new hub needs openssl for its certificate: install"
              " it (apt install openssl, dnf install openssl, brew install openssl), then run"
              " kaptyorka start --new-hub again", file=sys.stderr)
        return 1
    args.port = args.port or saved.get("port", 8765)
    args.host = args.host or saved.get("host")
    args.foreground = False
    args.no_manager = args.no_manager or (not args.manager and saved.get("manager") is False)
    args.first_start = first
    args.old_url = f"http://{saved.get('host') or _outbound_ip()}:{saved.get('port', 8765)}" if saved else None
    args.moved = False
    if new_tls:  # straight to "only": no machine has joined yet, so none has to move
        try:
            tls.make_certificate(*tls.default_names(args.host))
        except RuntimeError as e:
            print(f"not started: {e}", file=sys.stderr)
            return 1
        saved = {**saved, "tls": {"mode": "only", "use": "https", "port": args.port + 1,
                                  "since": time.time()}}
        tls.write_hub_json({**saved, "port": args.port, "host": args.host,
                            "manager": not args.no_manager})
    if (hub_unit is True and not first and args.port == saved.get("port", 8765)
            and args.host == saved.get("host") and (not args.no_manager) == saved.get("manager", True)):
        rc = _already_running(args)  # nothing changed: a restart would drop every agent's stream
    else:
        rc = _serve(args)
    if rc == 0:
        keep = {"tls": saved["tls"]} if isinstance(saved.get("tls"), dict) else {}  # kaptyorka tls
        tls.write_hub_json({"port": args.port, "host": args.host, "manager": not args.no_manager, **keep})
        # a moved hub needs the bridge to read the new address; `stop` may have turned it off
        bridge = service.is_active("kaptyorka-bridge")
        if bridge is False or (args.moved and bridge):
            try:
                for line in service.restart("kaptyorka-bridge"):
                    print(line)
            except service.ServiceError as e:
                print(e, file=sys.stderr)
                return 1
    return rc


NEW_HUB_NOTE = ("This creates a NEW hub: a new team with you as its admin. To add this machine to"
                " an existing team, stop and run `kaptyorka join <link>` (ask your admin, or"
                " Settings > Machines > Add machine on the page).\n"
                "not started; nothing changed. To create a new hub here: kaptyorka start --new-hub")


def _already_running(args) -> int:
    from kaptyorka.store import Store

    token = _token()
    admin = _admin_device(token)
    store = Store(paths.home() / "hub.db", legacy_token=token)
    try:
        _apply_manager(store, args)  # --manager clears the trust block; no restart needed
    finally:
        store.close()
    url = _public_url(args.host or _outbound_ip(), args.port)
    print(f"the hub is already running: {url}")
    print(PAGE_LINK.format(url=url, token=admin))
    return 0


def _public_url(host: str, port: int) -> str:
    """The hub's address for people and machines: https on its TLS port once it uses https."""
    from kaptyorka import tls

    return tls.base_url("http", f"{host}:{port}")


def _tls(args) -> int:
    """`kaptyorka tls`: encrypted connections to this machine's hub (tls.py)."""
    from kaptyorka import tls
    from kaptyorka.store import Store

    if not (paths.home() / "hub.db").exists():
        print("no hub here: run this on the hub machine", file=sys.stderr)
        return 1

    def restart() -> None:
        if service.is_active("kaptyorka-hub"):
            for line in service.restart("kaptyorka-hub"):
                print(line)

    store = Store(paths.home() / "hub.db", legacy_token=_token())
    try:
        return tls.admin(args.action, store, force=args.force, port=args.port, restart=restart)
    except (RuntimeError, service.ServiceError) as e:
        print(e, file=sys.stderr)
        return 1
    finally:
        store.close()


def _ago(seconds) -> str:
    """12s, 5m, 3h or 2d, then ago."""
    n = int(seconds)
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if n >= size:
            return f"{n // size}{unit} ago"
    return f"{n}s ago"


def _who(args) -> int:
    got = _admin_call("GET", "/api/feed")
    if got is None:
        return 1
    if got[0] != 200:
        print(_problem(got), file=sys.stderr)
        return 1
    feed = got[1]
    if not feed["agents"]:
        print("nobody is online")
        return 0
    rows = [("NAME", "LABEL", "STATUS", "ACTIVITY", "LAST SEEN")] + [
        (a["name"], a.get("label") or "", a["status"], a.get("activity") or "",
         _ago(a["last_seen_s"]))
        for a in feed["agents"]]
    w = [max(len(r[i]) for r in rows) for i in range(4)]
    for r in rows:
        print("  ".join(c.ljust(n) for c, n in zip(r, w)) + "  " + r[4])
    return 0


PAGE_HINT = "open your page: kaptyorka page"


def _page(args) -> int:
    """Print this device's own page link and open it in a browser where there is a screen."""
    cfg = paths.load_config()
    if not cfg.get("hub") or not cfg.get("token"):
        print("not joined: kaptyorka join <invite link>")
        return 1
    hub = cfg["hub"].rstrip("/")

    def ask(token: str) -> dict:
        try:
            got = http.request("GET", hub + "/api/me", token, timeout=5)
        except http.HubUnreachable:
            return {}
        return got[1] if got and got[0] == 200 and isinstance(got[1], dict) else {}

    # with sign-in with GitLab on, only the admin token opens the page: on the hub machine it is
    # in admin-token, even when this machine was joined again with an invite of its own
    token, me = cfg["token"], None
    try:
        admin = (paths.home() / "admin-token").read_text().strip()
    except (OSError, UnicodeDecodeError):
        admin = ""
    if admin and admin != token:
        got = ask(admin)
        if got.get("page") is True:
            token, me = admin, got
    if me is None:
        me = ask(token)
    url = f"{hub}/#t={token}"
    if me.get("page") is False and not me.get("gitlab_connect"):
        url = hub
        print(f"open {hub} and sign in with GitLab")
    elif me.get("page") is False:  # not linked yet: the link's Sign in with GitLab links them
        print(f"open this link and sign in with GitLab, which links your account: {url}")
    else:
        print(PAGE_LINK.format(url=hub, token=token))
    # with no screen (ssh), a text browser would take over the terminal: only print then
    screen = sys.platform == "darwin" or bool(os.environ.get("DISPLAY")
                                              or os.environ.get("WAYLAND_DISPLAY"))
    if screen:
        import webbrowser

        try:
            if webbrowser.open(url):
                print("opened in your browser")
        except Exception:
            pass
    return 0


def _status(args) -> int:
    cfg = paths.load_config()
    if not cfg.get("hub") or not cfg.get("token"):
        print("not joined: kaptyorka join <invite link>")
        return 1
    rc = _status_of(cfg)
    print(PAGE_HINT)
    return rc


def _status_of(cfg: dict) -> int:
    hub = cfg["hub"]
    print(f"joined to {hub} as {cfg.get('machine') or '?'}")
    ok = True
    bridge = service.is_active("kaptyorka-bridge") is True
    ok = ok and bridge
    print("bridge: running" if bridge else "bridge: stopped (kaptyorka join turns it back on)")
    try:
        saved = json.loads((paths.home() / "hub.json").read_text())
    except (OSError, ValueError):
        saved = None
    own = saved is not None and paths.is_own_hub(hub, saved)
    try:
        got = http.request("GET", hub.rstrip("/") + "/api/settings", cfg["token"])
    except http.HubUnreachable:
        got = None
    if got is None:
        if own and service.is_active("kaptyorka-hub") is False:
            print("hub: stopped (kaptyorka start)")
        else:
            print(f"hub: not reachable at {hub}")
        return 1
    if own:  # it answered, so it runs, even in the foreground
        print("hub: running")
        try:  # the staged update of this hub's version (an admin token only)
            roll = http.request("GET", hub.rstrip("/") + "/api/rollout", cfg["token"])
        except http.HubUnreachable:
            roll = None
        if roll and roll[0] == 200 and isinstance(roll[1], dict) and roll[1].get("line"):
            print(f"rollout: {roll[1]['line']}")
        from kaptyorka import tls

        st = tls.state()
        if st["mode"] != "off":  # encrypted connections (kaptyorka tls status for each machine)
            print(f"tls: {st['mode']}, machines use {st.get('use')}, https on port {st['port']}")
        else:  # a hub made before encryption was mandatory
            print(TLS_OFF)
    if got[0] == 401:
        said = got[1] if isinstance(got[1], str) and got[1] != "unauthorized" else ""
        print(f"hub: {said}" if said else "hub: refused this machine's token (ask your admin for a new invite link, "
              "then: kaptyorka join <link>)")
        return 1
    state, why = _manager_word(hub, cfg["token"], got)
    if state is not None:
        shown = {"up": f"running; {why}" if why else "running", "blocked": f"blocked: {why}" if why else "blocked",
                 "waiting": why or "waiting for its usage limit"}.get(state, state)
        pin = ""
        if isinstance(got[1], dict) and got[1].get("manager_model"):
            pin = f" (model {got[1]['manager_model']}, effort {got[1].get('manager_effort')})"
        print(f"manager: {shown}{pin}")
        if isinstance(got[1], dict) and got[1].get("manager_load"):
            print(f"manager load: {got[1]['manager_load']}")
        ok = ok and state in ("up", "asleep", "starting", "off", "waiting")  # asleep: an older hub
    return 0 if ok else 1


NOT_JOINED = "this machine has not joined a hub yet; run: kaptyorka join <invite link>"


def _problem(got) -> str:
    """One plain sentence for a hub answer that is not a success."""
    status, body = got
    text = ""
    if isinstance(body, str):
        text = next((l.strip() for l in body.splitlines() if l.strip()), "")
        if text.startswith("<") or len(text) > 200:  # a web page or a stack trace, not a sentence
            text = ""
    if status == 401:
        if isinstance(body, str) and body.startswith("the old shared sign-in"):
            return body.strip()  # the shared token is off: the hub says what to do
        return "the hub does not accept this machine's token; run kaptyorka join again"
    if status == 403 and text in ("", "admin only", "use your own admin token"):
        return "only the admin can do that; this machine is not signed in as the admin"
    if text:
        return text
    if status == 404:
        return "the hub has no such thing"
    if status == 409:
        return "that conflicts with what the hub already has"
    return f"the hub answered {status} and gave no reason; look at the hub's log"


_USE_HUB_KEY = {"on": False}  # set by --hub-key on an admin command (entry)


def _hub_key_target() -> "tuple[str, str] | None":
    """(this machine's own hub, the hub key from ~/.kaptyorka/admin-token) for --hub-key, or
    None after printing why not. Never sends the key to a hub this machine does not run."""
    try:
        saved = json.loads((paths.home() / "hub.json").read_text())
    except (OSError, ValueError):
        saved = _installed_hub_port()
    try:
        key = (paths.home() / "admin-token").read_text().strip()
    except (OSError, UnicodeDecodeError):
        key = ""
    if not saved or not key:
        print("--hub-key works only on the hub machine: this machine has no hub key"
              " (~/.kaptyorka/admin-token)", file=sys.stderr)
        return None
    hub = paths.load_config().get("hub") or f"http://127.0.0.1:{saved.get('port', 8765)}"
    if not paths.is_own_hub(hub, saved):
        print(f"this machine is joined to {hub}, not to the hub it runs; --hub-key is used only"
              " with this machine's own hub, so nothing was sent", file=sys.stderr)
        return None
    return hub.rstrip("/"), key


def _admin_call(method: str, path: str, body=None):
    """Call the hub with the saved config, or with --hub-key this machine's own hub with the hub
    key; (status, body), or None after printing why not."""
    if _USE_HUB_KEY["on"]:
        target = _hub_key_target()
        if target is None:
            return None
        hub, token = target
    else:
        cfg = paths.load_config()
        if not cfg.get("hub") or not cfg.get("token"):
            print(NOT_JOINED, file=sys.stderr)
            return None
        hub, token = cfg["hub"], cfg["token"]
    try:
        return http.request(method, hub + path, token, body)
    except http.HubUnreachable:
        print(http.unreachable(hub), file=sys.stderr)
        return None


def _invite(args) -> int:
    got = _admin_call("POST", "/api/people", {"name": args.person})
    if got is None:
        return 1
    if got[0] not in (200, 409):  # 409: the person already exists
        print(_problem(got), file=sys.stderr)
        return 1
    if got[0] == 200:  # said out loud, so a typo in the name shows
        print(f"added {args.person} to the team")
    personal = getattr(args, "personal", False)
    got = _admin_call("POST", "/api/invites", {"person": args.person,
                                               **({"kind": "personal"} if personal else {})})
    if got is None:
        return 1
    if got[0] != 200:
        print(_problem(got), file=sys.stderr)
        return 1
    url = str(got[1]["url"])
    if not personal:
        print(f"send this link to {args.person} (works once, for 7 days): {url}")
        return 0
    if not url.startswith("https://"):
        print(f"personal link for {args.person}: {url}\nthis hub has no encrypted connections, and the installer"
              " refuses http links: run  kaptyorka tls on  first, then make a new link")
        return 0
    from kaptyorka.secure import kap_installer
    ver = got[1].get("version")
    print(f"send this to {args.person} (the link works once, for 7 days). It is for a personal laptop in the"
          " secure mode: its installer takes the link, never `kaptyorka join`.")
    print(f"  link: {url}\n  " + kap_installer.install_sentence(ver if isinstance(ver, str) else ""))
    return 0


def _people(args) -> int:
    got = _admin_call("GET", "/api/people")
    if got is None:
        return 1
    if got[0] != 200:
        print(_problem(got), file=sys.stderr)
        return 1
    now = time.time()
    rows = [("NAME", "ROLE", "GITLAB", "DEVICES", "LAST SEEN")]
    for p in got[1]:
        # live machines only: no revoked devices and no GitLab page sign-ins (those end)
        machines = [d for d in p["devices"] if d.get("revoked_at") is None and d.get("expires") is None]
        used = [d["last_used"] for d in machines if d.get("last_used")]
        rows.append((p["name"], "team" if p.get("team") else p["role"], p.get("gitlab_user") or "-", str(len(machines)),
                     f"{round(now - max(used))}s ago" if used else "never"))
    w = [max(len(r[i]) for r in rows) for i in range(4)]
    for r in rows:
        print("  ".join(c.ljust(n) for c, n in zip(r, w)) + "  " + r[4])
    return 0


def _people_gitlab(args) -> int:
    done = _admin_json("POST", f"/api/people/{quote(args.name, safe='')}/gitlab",
                       {"username": args.username})
    if done is None:
        return 1
    kept = done.get("gitlab_user")
    print(f"{args.name} signs in with the GitLab user {kept}" if kept
          else f"{args.name} is no longer linked to GitLab")
    return 0


def _rules_call(method: str, path: str, body):
    """Call the hub for a rules push; the body on 200, else None after printing why."""
    got = _admin_call(method, path, body)
    if got is None:
        return None
    if got[0] == 403:
        print("only the admin's device may push rules", file=sys.stderr)
        return None
    if got[0] != 200:
        print(_problem(got), file=sys.stderr)
        return None
    return got[1]


def _read_team_file(path: Path):
    """The file's text, or None after printing why it cannot be read."""
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        print(f"cannot read {path}: not UTF-8 text", file=sys.stderr)
    except OSError as e:
        print(f"cannot read {path}: {e.strerror or e}", file=sys.stderr)
    return None


def _rules_push(args) -> int:
    from kaptyorka import rules
    from kaptyorka.store import KaptyorkaError

    root = Path(args.dir)
    rules_file = root / "RULES.md"
    if not rules_file.is_file():
        print(f"no RULES.md in {root}; make that file first", file=sys.stderr)
        return 1
    text = _read_team_file(rules_file)
    if text is None:
        return 1
    if len(text) > rules.MAX_TEXT:
        print(f"{rules_file} is too long: {len(text)} characters, limit {rules.MAX_TEXT}", file=sys.stderr)
        return 1
    skills_dir = root / "skills"
    skill_files = sorted(f for f in skills_dir.glob("*.md") if not f.is_dir()) if skills_dir.is_dir() else []
    skills = {}
    for f in skill_files:  # everything is read and checked before anything is uploaded
        try:
            name = rules.check_name(f.stem)
        except KaptyorkaError as e:
            print(f"{f.name}: {e}", file=sys.stderr)
            return 1
        body = _read_team_file(f)
        if body is None:
            return 1
        if len(body) > rules.MAX_TEXT:
            print(f"{f} is too long: {len(body)} characters, limit {rules.MAX_TEXT}", file=sys.stderr)
            return 1
        skills[name] = body
    if not args.force:  # rules accepted or edited on the page live only on the hub
        cur = _rules_call("GET", "/api/rules", None)
        if cur is None:
            return 1
        have = {line.strip() for line in text.splitlines()}
        missing = [line.strip() for line in str(cur.get("text") or "").splitlines()
                   if line.strip() and line.strip() not in have]
        if missing:
            print("the hub has rules not in RULES.md (edited on the page or accepted proposals):",
                  file=sys.stderr)
            for line in missing:
                print("  " + line, file=sys.stderr)
            print("add them to RULES.md or push with --force", file=sys.stderr)
            return 1
    sent = _rules_call("POST", "/api/rules", {"text": text})
    if sent is None:
        return 1
    got = _admin_call("PUT", "/api/skills", {"skills": skills})
    if got is None:
        return 1
    if got[0] != 200:
        answer = _problem(got)
        print(f"skills upload failed ({got[0]}): {answer}; the rules were already pushed as v{sent['version']}",
              file=sys.stderr)
        return 1
    done = got[1]
    print(f"team rules v{sent['version']}; skills: {len(done['added'])} added, "
          f"{len(done['changed'])} changed, {len(done['removed'])} removed")
    if not skill_files and done["removed"]:  # no skills/ folder: the push replaced the whole set
        print(f"no skills/ folder in {root}: all team skills removed")
    return 0


def _admin_do(method: str, path: str, body: dict, done: str) -> int:
    """One admin call that answers 204: print `done`, or the hub's message and exit 1."""
    got = _admin_call(method, path, body)
    if got is None:
        return 1
    if got[0] not in (200, 204):
        print(_problem(got), file=sys.stderr)
        return 1
    print(done)
    return 0


GRANT_SHAPES = "use <project>:<role> (read, write or manage) or machine:<host>"


def _grant(args) -> int:
    if args.target.startswith("machine:"):
        host = args.target[len("machine:"):]
        return _admin_do("POST", f"/api/machines/{quote(host, safe='')}/grant",
                         {"person": args.person}, f"granted {args.person} {args.target}")
    project, _, role = args.target.rpartition(":")
    if not project or not role:
        print(GRANT_SHAPES, file=sys.stderr)
        return 1
    return _admin_do("POST", f"/api/projects/{quote(project, safe='')}/grant",
                     {"person": args.person, "role": role}, f"granted {args.person} {args.target}")


def _revoke(args) -> int:
    if args.target.startswith("machine:"):
        host = args.target[len("machine:"):]
        path = f"/api/machines/{quote(host, safe='')}/revoke"
    elif ":" in args.target:
        print("use <project> or machine:<host>; to change a project role, " + GRANT_SHAPES,
              file=sys.stderr)
        return 1
    else:
        path = f"/api/projects/{quote(args.target, safe='')}/revoke"
    return _admin_do("POST", path, {"person": args.person}, f"revoked {args.person} {args.target}")


def _machine_owner(args) -> int:
    return _admin_do("POST", f"/api/machines/{quote(args.host, safe='')}/owner",
                     {"person": args.person}, f"{args.host} owned by {args.person}")


def _machine_team(args) -> int:
    if sum(map(bool, (args.name, args.person, args.undo))) != 1:
        print("give a new team machine's name, --from <person> or --undo <team machine>",
              file=sys.stderr)
        return 1
    if args.undo:
        done = _admin_json("DELETE", f"/api/people/{quote(args.undo, safe='')}/team")
        if done is None:
            return 1
        print(f"{done['name']} is a person again (member); it hosts no one else's workers."
              " A former admin role or host ownership: kaptyorka people role / machine owner")
        return 0
    if args.person:
        done = _admin_json("POST", f"/api/people/{quote(args.person, safe='')}/team")
        if done is None:
            return 1
        print(f"{done['name']} is now a team machine; its machines keep working, and anyone"
              " with the write role in a project can start workers there")
        return 0
    got = _admin_call("POST", "/api/team-machines", {"name": args.name})
    if got is None:
        return 1
    if got[0] != 200:
        print(_problem(got), file=sys.stderr)
        return 1
    print(f"team machine {args.name} added; on its shared account, run:")
    print(got[1]["command"])
    return 0


def _machine_move(args) -> int:
    """`device`: a device id, or a joined machine's name (kaptyorka people lists them)."""
    dev = args.device
    if not dev.isdigit():
        got = _admin_call("GET", "/api/team/machines")
        if got is None:
            return 1
        if got[0] != 200:
            print(_problem(got), file=sys.stderr)
            return 1
        found = [d for m in got[1] for d in m["devices"] if d["name"] == dev]
        if not found:
            print(f"no machine named {dev}", file=sys.stderr)
            return 1
        if len(found) > 1:
            print(f"{len(found)} machines are named {dev}; use the id: "
                  + ", ".join(f"{d['id']} ({d['person']})" for d in found), file=sys.stderr)
            return 1
        dev = str(found[0]["id"])
    got = _admin_call("POST", f"/api/devices/{dev}/move", {"person": args.person})
    if got is None:
        return 1
    if got[0] != 200:
        print(_problem(got), file=sys.stderr)
        return 1
    print(f"moved {got[1]['device']} from {got[1]['from']} to {got[1]['to']}")
    return 0


def _machine_gpu_queue(args) -> int:
    if args.off == bool(args.lock):
        print("give the lock file's full path, or --off", file=sys.stderr)
        return 1
    body = {"off": True} if args.off else {"lock": args.lock, "shares": args.shares}
    return _admin_do("POST", f"/api/machines/{quote(args.machine, safe='')}/gpu-queue", body,
                     f"{args.machine}: GPU queue off" if args.off else
                     f"{args.machine}: GPU queue on {args.lock} ({args.shares} shares)")


def _machine_visible(args) -> int:
    show = args.machine_cmd == "show"
    return _admin_do("POST", f"/api/people/{quote(args.person, safe='')}/team-machines/{quote(args.machine, safe='')}",
                     {"visible": show},
                     f"{args.machine} is {'shown to' if show else 'hidden from'} {args.person}")


def _project_add(args) -> int:
    return _admin_do("POST", "/api/projects",
                     {"name": args.name, "repo": args.repo, "description": args.desc},
                     f"project {args.name} added")


def _admin_json(method: str, path: str, body=None):
    """One admin call; its answer on 2xx, else None after printing the hub's sentence."""
    got = _admin_call(method, path, body)
    if got is None:
        return None
    if got[0] not in (200, 204):
        print(_problem(got),
              file=sys.stderr)
        return None
    return got[1] if got[1] is not None else {}


def _confirm(question: str, yes: bool) -> bool:
    if yes:
        return True
    try:
        answer = input(f"{question} [y/N] ")
    except EOFError:
        answer = ""
    if answer.strip().lower() in ("y", "yes"):
        return True
    print("nothing changed")
    return False


def _people_remove(args) -> int:
    if not _confirm(f"Remove {args.name}? Their devices stop working at once; their messages"
                    " and notes stay.", args.yes):
        return 1
    done = _admin_json("DELETE", f"/api/people/{quote(args.name, safe='')}")
    if done is None:
        return 1
    print(f"removed {args.name}: {done['devices']} devices stopped, {done['workers']} workers"
          f" closed, {done['grants']} grants and {done['requests']} requests dropped")
    for w in done.get("still_running", []):
        print(f"{w['worker']} may still run on {w['host']}; close it on that machine")
    return 0


def _people_role(args) -> int:
    got = _admin_call("POST", f"/api/people/{quote(args.name, safe='')}/role", {"role": args.role})
    if got is None:
        return 1
    if got[0] not in (200, 204):  # 204: a 0.9.18 hub
        print(_problem(got), file=sys.stderr)
        return 1
    print(f"{args.name} is now {'an' if args.role == 'admin' else 'a'} {args.role}")
    if isinstance(got[1], dict) and got[1].get("note"):
        print(got[1]["note"])
    return 0


def _people_revoke(args) -> int:
    """Sign one lost device out; the person stays."""
    rows = _admin_json("GET", "/api/people")
    if rows is None:
        return 1
    p = next((p for p in rows if p["name"] == args.name), None)
    if p is None:
        print(f"no person named {args.name}", file=sys.stderr)
        return 1
    live = [d for d in p["devices"] if d.get("revoked_at") is None and not d.get("legacy")]
    dev = next((d for d in live if d["name"] == args.device), None)
    if dev is None:
        names = ", ".join(d["name"] for d in live) or "none"
        print(f"{args.name} has no device named {args.device} (devices: {names})", file=sys.stderr)
        return 1
    return _admin_do("POST", f"/api/devices/{dev['id']}/revoke", {},
                     f"{args.device} of {args.name} is signed out")


def _manager_model(args) -> int:
    body = {k: v for k, v in (("manager_model", args.model), ("manager_effort", args.effort)) if v}
    if not body:
        got = _admin_call("GET", "/api/settings", None)
        if got is None or got[0] != 200:
            print(_problem(got) if got else "the hub did not answer", file=sys.stderr)
            return 1
        print(f"model {got[1].get('manager_model')}, effort {got[1].get('manager_effort')}")
        return 0
    return _admin_do("POST", "/api/settings", body,
                     "saved; the manager uses it from its next start")


def _lesson(args) -> int:
    if not args.text:
        got = _admin_call("GET", "/api/lessons", None)
        if got is None or got[0] != 200:
            print(_problem(got) if got else "the hub did not answer", file=sys.stderr)
            return 1
        print(got[1] or "no lessons yet")
        return 0
    return _admin_do("POST", "/api/lessons", {"text": " ".join(args.text)},
                     "lesson saved; the manager's next run starts with it")


def _auto_doors(args) -> int:
    return _admin_do("POST", "/api/settings", {"auto_doors": args.state == "on"},
                     f"doors between sessions of one shared project open by themselves: {args.state}")


def _manager_doors(args) -> int:
    return _admin_do("POST", "/api/settings", {"manager_doors": args.state == "on"},
                     f"the manager opens doors for a teammate's own request: {args.state}")


def _open_team(args) -> int:
    if args.state is None:
        got = _admin_call("GET", "/api/settings", None)
        if got is None or got[0] != 200:
            print(_problem(got) if got else "the hub did not answer", file=sys.stderr)
            return 1
        print("open team: " + ("on" if got[1].get("open_team") else "off"))
        return 0
    return _admin_do("POST", "/api/settings", {"open_team": args.state == "on"},
                     "open team: " + ("on: every team session sees and messages the others directly"
                                      if args.state == "on" else
                                      "off: members reach their own sessions and the manager; doors as before"))


def _shared_token(args) -> int:
    return _admin_do("POST", f"/api/legacy/{args.state}", {}, f"the shared token is {args.state}")


def _invites(args) -> int:
    if args.cancel:
        return _admin_do("DELETE", f"/api/invites/{quote(args.cancel, safe='')}", None,
                         "invite cancelled")
    rows = _admin_json("GET", "/api/invites")
    if rows is None:
        return 1
    if not rows:
        print("no open invites")
        return 0
    now = time.time()
    table = [("PERSON", "EXPIRES IN", "STATE", "CODE")]
    for r in rows:  # a used invite can still link its person's GitLab until they link one
        table.append((r["person"], f"{max(0, round((r['expires'] - now) / 3600))}h",
                      "used" if r.get("used") else "open", r["code"]))
    w = [max(len(r[i]) for r in table) for i in range(3)]
    for r in table:
        print("  ".join(c.ljust(n) for c, n in zip(r, w)) + "  " + r[3])
    return 0


def _project_edit(args) -> int:
    return _admin_do("POST", f"/api/projects/{quote(args.name, safe='')}",
                     {"description": args.description}, f"project {args.name} updated")


def _project_remove(args) -> int:
    if not _confirm(f"Remove {args.name}? Its notes stay, visible to you under Archived;"
                    " people lose their roles in it.", args.yes):
        return 1
    done = _admin_json("DELETE", f"/api/projects/{quote(args.name, safe='')}")
    if done is None:
        return 1
    print(f"removed the project {args.name}: {done['grants']} grants dropped;"
          " its notes stay under Archived; its sessions leave the hub"
          " and their messages are deleted")
    return 0


def _gitlab_print(st: dict) -> int:
    if not st.get("on"):
        print("GitLab project list: off (kaptyorka gitlab set <url> <group> turns it on)")
        return 0
    print(f"GitLab:     {st['url']}")
    print(f"group:      {st['group']}")
    print(f"token file: {st['token_file']}: {st['token']}")
    rc = 0
    if st.get("error"):
        print(f"projects:   none listed: {st['error']}")
        rc = 1
    else:
        print(f"projects:   {st['count']}")
    if "signin" in st:  # an older hub has no sign-in
        hub = paths.load_config().get("hub", "http://<hub>").rstrip("/")
        print("sign-in:    on" if st["signin"] is None else f"sign-in:    off: {st['signin']}")
        print(f"            GitLab app redirect URI: {hub}/auth/gitlab/callback (scope read_user)")
        from urllib.parse import urlsplit

        from kaptyorka import tls

        u = urlsplit(hub)
        moved = tls.base_url(u.scheme or "http", u.netloc) if u.netloc else hub
        if moved != hub:  # on the hub machine during the move to https: GitLab needs both lines
            print(f"            and, for https: {moved}/auth/gitlab/callback")
    return rc


def _gitlab_set(args) -> int:
    st = _admin_json("POST", "/api/gitlab", {"url": args.url, "group": args.group})
    return 1 if st is None else _gitlab_print(st)


def _gitlab_off(args) -> int:
    return _admin_do("DELETE", "/api/gitlab", None,
                     "GitLab project list off; the projects on the hub stay")


def _gitlab_status(args) -> int:
    st = _admin_json("GET", "/api/gitlab")
    return 1 if st is None else _gitlab_print(st)


def _stop(args) -> int:
    hub_stopped = False
    units = (("kaptyorka-bridge", "bridge"), ("kaptyorka-hub", "hub"))
    for unit, name in units[1:] if getattr(args, "hub", False) else units:
        active = service.is_active(unit)
        if active is None:  # never installed here (a member machine has no hub)
            continue
        if not active:
            print(f"{name} already stopped")
            continue
        try:
            done = service.stop(unit)
        except service.ServiceError as e:
            print(e, file=sys.stderr)
            return 1
        if done[0].endswith("not running"):
            print(f"could not stop the {name}", file=sys.stderr)
            return 1
        print(f"{name} stopped")
        hub_stopped = hub_stopped or name == "hub"
    if hub_stopped:
        print("teammates cannot reach the hub until: kaptyorka start")
    return 0


def _restart(was_active: dict, run) -> int:
    """Restart the units that ran before the update; leave stopped ones off."""
    for unit, active in was_active.items():
        if active is None:
            continue
        if not active:
            print(f"{unit}: stopped, left off")
            continue
        try:
            for line in service.restart(unit, run=run):
                print(line)
        except service.ServiceError as e:
            print(f"{unit}: {e}", file=sys.stderr)
            return 1
    return 0


def _remove(args) -> int:
    from kaptyorka import remove

    return remove.main()


def _manager_word(hub: str, token: str, settings) -> tuple:
    """(state, reason) of the manager. Settings are for admins; a machine whose person is not one
    (the hub's own account as a team machine) reads the state word every member gets."""
    if settings[0] == 200 and isinstance(settings[1], dict):
        return settings[1].get("manager_state"), settings[1].get("manager_reason") or ""
    try:
        feed = http.request("GET", hub.rstrip("/") + "/api/feed", token)
    except http.HubUnreachable:
        return None, ""
    if feed is not None and feed[0] == 200 and isinstance(feed[1], dict):
        return feed[1].get("manager"), ""
    return None, ""


def _manager_runs_here() -> bool:
    """True on the hub's own machine while the manager is switched on (the test `status` uses)."""
    cfg = paths.load_config()
    if not cfg.get("hub") or not cfg.get("token"):
        return False
    try:
        saved = json.loads((paths.home() / "hub.json").read_text())
    except (OSError, ValueError):
        return False
    if not paths.is_own_hub(cfg["hub"], saved):
        return False
    try:
        got = http.request("GET", cfg["hub"].rstrip("/") + "/api/settings", cfg["token"])
    except http.HubUnreachable:
        return False
    if got is None:
        return False
    return _manager_word(cfg["hub"], cfg["token"], got)[0] not in (None, "off")


def _leave(args, isatty=None, ask=input) -> int:
    from kaptyorka import remove

    if not getattr(args, "yes", False) and _manager_runs_here():
        line = "this machine runs the hub's manager; leaving stops it until you join again."
        if not (sys.stdin.isatty() if isatty is None else isatty):
            print(f"{line} add --yes to leave anyway", file=sys.stderr)
            return 1
        try:
            answer = ask(f"{line} Leave anyway? [y/N] ")
        except (EOFError, KeyboardInterrupt):
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("nothing changed")
            return 0
    return remove.leave()


def _update(args, run=subprocess.run) -> int:
    venv = Path(sys.prefix)
    if not (venv / "pipx_metadata.json").exists():  # pipx writes this into every venv it makes
        print("kaptyorka was not installed with pipx; update it the way you installed it", file=sys.stderr)
        return 1
    was_active = {unit: service.is_active(unit, run=run) for unit in ("kaptyorka-bridge", "kaptyorka-hub")}
    try:
        r = run(["pipx", "upgrade", "--pip-args=--no-cache-dir", "kaptyorka"], capture_output=True, text=True)
        new = run([str(venv / "bin/kaptyorka"), "--version"], capture_output=True, text=True) if r.returncode == 0 else r
    except FileNotFoundError:
        print("pipx not found", file=sys.stderr)
        return 1
    if r.returncode != 0:
        print((r.stderr or r.stdout).strip() or "pipx upgrade failed", file=sys.stderr)
        return 1
    latest = new.stdout.strip().removeprefix("kaptyorka ")
    if latest == __version__:
        print(f"kaptyorka {__version__} is already the latest")  # a restart would drop the team's streams
        return 0
    print(f"kaptyorka {__version__} -> {latest}")
    return _restart(was_active, run)


def _mcp(args) -> int:
    from kaptyorka import shim

    cfg = paths.load_config()
    if not cfg.get("hub") or not cfg.get("token"):
        print(NOT_JOINED, file=sys.stderr)
        return 1
    shim.run(cfg, args.workspace)
    return 0


def _bridge(args) -> int:
    from kaptyorka.adapters import all_adapters
    from kaptyorka.bridge import Bridge, install_commands, joined_adapters, log

    cfg = paths.load_config()
    if not cfg.get("hub") or not cfg.get("token") or not cfg.get("machine"):
        print(NOT_JOINED, file=sys.stderr)
        return 1
    adapters = [a for a in all_adapters(log) if a.installed()]
    exe = Path(sys.argv[0])  # the path join installed the service with, as join picks it
    install_commands(joined_adapters(cfg, adapters),
                     str(exe if exe == Path.home() / ".local/bin/kaptyorka" else exe.resolve()), log)
    Bridge(cfg, joined_adapters(cfg, adapters), log).run()
    return 0


def _hook(args) -> int:
    from kaptyorka import hook

    stdin = ""
    try:  # a tool that keeps the pipe open must not block the hook
        if not sys.stdin.isatty() and select.select([sys.stdin], [], [], 0.5)[0]:
            stdin = sys.stdin.read()
    except (OSError, ValueError):
        pass
    return hook.main(args.tool, args.event, stdin)


def _hub(args) -> int:
    from kaptyorka import offhub

    code, line = offhub.command(args.words)
    print(line)  # stdout either way: Claude Code shows what the `!` line printed
    return code


def _overnight(args) -> int:
    from kaptyorka import overnight

    sid = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if not sid:
        print("kaptyorka: overnight works only inside a Claude Code session")
        return 1
    if args.what == "status":
        print(overnight.status_line(sid))
        return 0
    if overnight.state(sid) is None:
        print("kaptyorka: overnight mode is off for this session")
        return 1
    if args.what == "note":
        overnight.note(sid, args.kind, args.text)
        print("kaptyorka: noted for the morning report")
    elif args.what == "clash":
        print(overnight.clash(sid, args.scope, args.rule, args.cls))
    else:
        text = overnight.finish(sid, "turned off with kaptyorka overnight off")
        print("kaptyorka: overnight mode is off. Morning report: "
              + str(overnight.save_report(sid, text)))
    return 0


def _token_works(cfg: dict) -> bool:
    """The saved token is still accepted by its hub. A hub that does not answer counts as yes:
    the refusal stays, so a down hub never costs the machine its token."""
    try:
        return http.request("GET", cfg["hub"] + "/api/feed", cfg["token"])[0] == 200
    except http.HubUnreachable:
        return True


def _join(args) -> int:
    from kaptyorka import join

    try:
        extra = {"env": join.read_env(sys.stdin.read())} if args.env_stdin else {}
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    if args.invite:
        old = paths.load_config()
        link_hub = re.match(r"https?://[^/\s]+", args.invite.strip())
        if (old.get("hub") and old.get("token") and link_hub and link_hub.group().lower() == old["hub"].rstrip("/").lower()
                and _token_works(old)):
            # redeeming would spend the invite and replace this machine's token (the admin's, on the hub machine)
            print(f"this machine is already joined to {old['hub']} as {old.get('machine') or args.name}. "
                  "To repair it: kaptyorka join", file=sys.stderr)
            return 1
        got = join.redeem(args.invite, args.name)
        if got is None:
            return 1
        hub, token, secret, person = got
        from kaptyorka import tls

        pin = tls.split_invite(args.invite)[1]
        if old.get("hub") and old.get("token"):
            same = old["hub"].rstrip("/").lower() == hub.rstrip("/").lower()
            print(f"rejoined {hub}" if same else f"moved from {old['hub']} to {hub}")
        # the invite is spent: keep the token so a plain `kaptyorka join` can retry
        cfg = {"hub": hub, "token": token, "machine": args.name, "secret": secret}
        if person:
            cfg["person"] = person
        if pin and hub.startswith("https://"):
            cfg["hub_pins"] = [pin]
        paths.save_config(cfg)
        moved = bool(old.get("token")) and (old.get("hub"), old.get("token")) != (hub, token)
        return join.main(hub, token, args.name, only=args.only, secret=secret, person=person,
                         first=True, moved=moved, pins=[pin] if pin else None,
                         verbose=getattr(args, "verbose", False), **extra)
    if not args.hub and not args.token:  # no flags: the previous arguments, saved by the last join
        cfg = paths.load_config()
        if not cfg.get("hub") or not cfg.get("token"):
            print(NOT_JOINED, file=sys.stderr)
            return 1
        return join.main(cfg["hub"], cfg["token"], cfg.get("machine") or args.name, only=cfg.get("tools"), verbose=getattr(args, "verbose", False), **extra)
    if not (args.hub and args.token):
        print("join needs both --hub and --token, or an invite link: kaptyorka join <invite link>", file=sys.stderr)
        return 2
    fp = _fingerprint_arg(getattr(args, "fingerprint", None))
    if fp is False:
        print("--fingerprint takes the hub certificate's SHA-256: 64 hex digits", file=sys.stderr)
        return 2
    if fp:
        extra["pins"] = [fp]
    return join.main(args.hub, args.token, args.name, only=args.only, verbose=getattr(args, "verbose", False), **extra)


def _fingerprint_arg(value):
    """--fingerprint as 64 lower-case hex digits; None when not given, False when malformed."""
    if not value:
        return None
    v = value.strip().lower().replace(":", "")
    v = v[7:] if v.startswith("sha256=") else v
    return v if re.fullmatch(r"[0-9a-f]{64}", v) else False


def _fleet_add(args) -> int:
    from kaptyorka import fleet

    cfg = paths.load_config()
    if not args.person:  # your own machines: the person this machine is signed in as
        me = _admin_call("GET", "/api/me")
        if me is None:
            return 1
        args.person = me[1].get("person") if me[0] == 200 and isinstance(me[1], dict) else ""
        if not args.person:
            print("cannot tell who you are on the hub: add --person NAME", file=sys.stderr)
            return 1
        print(f"these machines become {args.person}'s (--person NAME for someone else's)")

    def invite(person: str) -> str:
        got = _admin_call("POST", "/api/invites", {"person": person})
        if got is None or got[0] != 200:
            raise RuntimeError(_problem(got) if got else "could not make an invite")
        return got[1]["url"]

    try:
        lines = fleet.add(args.targets, args.person, Path(args.key_from) if args.key_from else None,
                          cfg.get("hub", ""), invite, run=subprocess.run)
    except (RuntimeError, OSError, ValueError) as e:
        for line in getattr(e, "lines", []):
            print(line)
        print(e, file=sys.stderr)
        return 1
    for line in lines:
        print(line)
    return 1 if any(": failed at " in l or l.endswith(": not a user@host") for l in lines) else 0


def _login_copy(args) -> int:
    from kaptyorka import login_copy

    if args.tool:
        ok, line = login_copy.copy(args.target, force=args.force, tool=args.tool)
        lines = [line]
    else:
        ok, lines = login_copy.copy_all(args.target, force=args.force)
    for line in lines:
        print(line)
    return 0 if ok else 1


def _fleet_list(args) -> int:
    from kaptyorka import fleet

    got = _admin_call("GET", "/api/machines")
    if got is None:
        return 1
    if got[0] != 200:
        print(_problem(got), file=sys.stderr)
        return 1
    lines = fleet.list(got[1])
    for line in lines or ["no machines yet"]:
        print(line)
    return 0


def _fleet_rollout(args) -> int:
    """The staged update of the hub's version: status, go (update the rest now), hold."""
    got = _admin_call("GET", "/api/rollout") if args.action == "status" else \
        _admin_call("POST", "/api/rollout", {"go": args.action == "go"})
    if got is None:
        return 1
    if got[0] != 200:
        print(_problem(got), file=sys.stderr)
        return 1
    print(got[1]["line"])
    if args.action == "status" and got[1].get("behind"):
        print("not updated yet: " + ", ".join(got[1]["behind"]))
    return 0


def _backup(args) -> int:
    from kaptyorka import backup

    home = paths.home()
    if args.nightly:
        try:
            backup._check_dest(args.dest)
            if not shutil.which("gpg"):
                print("gpg not found: nightly backups will be unencrypted")
            for line in service.install_timer("kaptyorka-backup",
                                              [str(Path(sys.argv[0]).resolve()), "backup", args.dest]):
                print(line)
            # made now, not at the first night's run, so its copy can be kept from the start
            print(f"backup passphrase in {backup._passfile(home)}, keep a copy")
        except (ValueError, OSError, service.ServiceError) as e:
            print(e, file=sys.stderr)
            return 1
        return 0
    return backup.run_backup(home, args.dest, subprocess.run)


def _restore(args) -> int:
    from kaptyorka import backup

    return backup.restore(paths.home(), Path(args.file), subprocess.run)


def _doctor(args) -> int:
    from kaptyorka import doctor

    return doctor.run(paths.load_config(), fix=args.fix)


def _hub_state(args) -> int:
    from kaptyorka import hubstate

    return hubstate.main_state(args)


def _statusline(args) -> int:
    from kaptyorka import hubstate

    return hubstate.main_statusline(args)


def entry() -> None:
    argv = sys.argv[1:]
    # a status line runs these on every update: skip building the whole parser
    if len(argv) in (2, 3) and argv[0] == "hub-state" and not any(a.startswith("-") for a in argv[1:]):
        sys.exit(_hub_state(argparse.Namespace(session_id=argv[1], seen_ms=(argv[2:] or [None])[0])))
    if argv[:1] == ["statusline"] and "-h" not in argv[1:2] and "--help" not in argv[1:2]:
        sys.exit(_statusline(argparse.Namespace(command=argv[1:])))
    p = argparse.ArgumentParser(prog="kaptyorka", description="A team hub for coding agents: run the hub, invite people, give them access to projects.")
    p.add_argument("--version", action="version", version=f"kaptyorka {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="{start,join,leave,stop,update,remove,invite,people,"
                            "invites,project,grant,revoke,machine,who,status,page,doctor,fleet,login-copy,rules,backup,restore}")
    hide = argparse.SUPPRESS  # subparsers are hidden by giving them no help text
    s = sub.add_parser("start", help="run the hub on this machine (again, with the same settings)")
    s.add_argument("--port", type=int, help="hub port (default 8765)")
    s.add_argument("--host", help="address shown to the team (default: this machine's IP)")
    m = s.add_mutually_exclusive_group()
    m.add_argument("--no-manager", action="store_true", help="do not keep a manager session")
    m.add_argument("--manager", action="store_true", help="keep a manager session (the default)")
    s.add_argument("--new-hub", action="store_true",
                   help="first start only: create a NEW hub (a new team) here; to add this"
                   " machine to a team, use kaptyorka join <link> instead")
    s.set_defaults(run=_start)
    j = sub.add_parser("join", help="connect this machine to a hub with the invite link your admin sent (with no flags: retry the last join)")
    j.add_argument("invite", nargs="?", help="invite link from your admin")
    j.add_argument("--hub", help="hub address")
    j.add_argument("--token", help="hub token")
    j.add_argument("--fingerprint", help="an https hub certificate's SHA-256 (64 hex digits), as `kaptyorka tls status` prints it")
    j.add_argument("--name", default=_default_name(), help="this machine's name on the team (default: user@host)")
    j.add_argument("-v", "--verbose", action="store_true", help="show every step it took")
    j.add_argument("--only", action="append", help=hide)
    j.add_argument("--env-stdin", action="store_true", help=hide)
    j.set_defaults(run=_join)
    lv = sub.add_parser("leave", help="leave the hub: undo join on this machine, keep kaptyorka "
                        "installed; join brings it back")
    lv.add_argument("--yes", action="store_true", help="do not ask first")
    lv.set_defaults(run=_leave)
    st = sub.add_parser("stop", help="stop the hub and the bridge on this machine "
                        "(start brings back the hub; join brings back the bridge)")
    st.add_argument("--hub", action="store_true", help="stop only this account's own hub"
                    " (kaptyorka start); the bridge keeps reporting to the hub it joined")
    st.set_defaults(run=_stop)
    sub.add_parser("update", help="update kaptyorka (pipx) to the latest version and restart "
                   "the services").set_defaults(run=_update)
    sub.add_parser("remove", help="remove kaptyorka from this machine completely").set_defaults(run=_remove)
    # called by service units and tool configs, not by people
    v = sub.add_parser("serve")
    v.add_argument("--port", type=int, default=8765)
    v.add_argument("--host")
    v.add_argument("--foreground", action="store_true")
    v.add_argument("--no-manager", action="store_true")
    v.add_argument("--manager-url")
    v.set_defaults(run=_serve)
    i = sub.add_parser("invite", help="make an invite link for a person (works once, for 7 days); adds them if new")
    i.add_argument("person", help="the person's name")
    i.add_argument("--personal", action="store_true",
                   help="for a personal laptop in the secure mode (its chats run in a box); fixed for good")
    i.set_defaults(run=_invite)
    pp = sub.add_parser("people", help="list the team, or remove a person or change a role")
    pp.set_defaults(run=_people)
    ps = pp.add_subparsers(dest="people_cmd")
    pr = ps.add_parser("remove", help="take a person off the team: their devices stop working, their access goes")
    pr.add_argument("name", help="the person's name")
    pr.add_argument("--yes", action="store_true", help="do not ask first")
    pr.set_defaults(run=_people_remove)
    pv = ps.add_parser("revoke", help="sign out one device of a person (a lost laptop); the person stays")
    pv.add_argument("name", help="the person's name")
    pv.add_argument("device", help="the device's name")
    pv.set_defaults(run=_people_revoke)
    pl = ps.add_parser("role", help="make a person an admin, a member or a manager",
                       epilog=RECOVER, formatter_class=argparse.RawDescriptionHelpFormatter)
    pl.add_argument("name", help="the person's name")
    pl.add_argument("role", choices=("admin", "member", "manager"), help="the new role")
    pl.set_defaults(run=_people_role)
    pg = ps.add_parser("gitlab", help="link a person to their GitLab username, for Sign in with GitLab"
                       " ('' unlinks)")
    pg.add_argument("name", help="the person's name")
    pg.add_argument("username", help="their GitLab username, or '' to unlink")
    pg.set_defaults(run=_people_gitlab)
    iv = sub.add_parser("invites", help="list the invite links nobody has used yet; --cancel stops one")
    iv.add_argument("--cancel", metavar="code", help="cancel the invite with this code (see the CODE column; a code starting with - also works as --cancel=CODE)")
    iv.set_defaults(run=_invites)
    grants = []
    for name, run, what, shape in (
            ("grant", _grant, "give a person a role in a project (read, write or manage), or use of a machine",
             "<project>:<role> (read, write or manage) or machine:<host>"),
            ("revoke", _revoke, "take a person's access to a project or a machine away",
             "<project> or machine:<host>")):
        g = sub.add_parser(name, help=what)
        grants.append(g)
        g.add_argument("person", help="the person's name")
        g.add_argument("target", help=shape)
        g.set_defaults(run=run)
    pj = sub.add_parser("project", help="register, edit or remove a project").add_subparsers(
        dest="project_cmd", required=True, metavar="{add,edit,remove}")
    pa = pj.add_parser("add", help="register a project so people can be given access to it")
    pa.add_argument("name", help="the project's name")
    pa.add_argument("--repo", default="", help="where the code lives (a git address), optional")
    pa.add_argument("--desc", default="", help="one line about the project, optional")
    pa.set_defaults(run=_project_add)
    pe = pj.add_parser("edit", help="change a project's description")
    pe.add_argument("name", help="the project's name")
    pe.add_argument("--description", required=True, help="the new one-line description")
    pe.set_defaults(run=_project_edit)
    px = pj.add_parser("remove", help="remove a project: its notes are kept under Archived; project add brings it back")
    px.add_argument("name", help="the project's name")
    px.add_argument("--yes", action="store_true", help="do not ask first")
    px.set_defaults(run=_project_remove)
    gl = sub.add_parser("gitlab", help="list the team's GitLab group's projects on the Team page"
                        " (read-only; the hub still decides access)").add_subparsers(
        dest="gitlab_cmd", required=True, metavar="{set,off,status}")
    gs = gl.add_parser("set", help="read projects from this GitLab group; the token goes in"
                       " ~/.kaptyorka/gitlab-token on the hub machine (chmod 600)")
    gs.add_argument("url", help="the GitLab address, like https://gitlab.example")
    gs.add_argument("group", help="the group's path, like team or team/sub")
    gs.set_defaults(run=_gitlab_set)
    gl_rest = [gl.add_parser("off", help="stop listing GitLab projects; projects on the hub stay"),
               gl.add_parser("status", help="show the GitLab address, group, token file and"
                             " project count")]
    gl_rest[0].set_defaults(run=_gitlab_off)
    gl_rest[1].set_defaults(run=_gitlab_status)
    mo = sub.add_parser("manager-model", help="the manager's model and effort (from its next start);"
                        " with nothing given, show them")
    mo.add_argument("model", nargs="?", help="claude-opus-5-5 (the default), opus, sonnet, haiku or fable")
    mo.add_argument("--effort", help="low, medium (the default), high, xhigh or max")
    mo.set_defaults(run=_manager_model)
    ls = sub.add_parser("lesson", help="give the manager a lesson it keeps (a correction, one line);"
                        " with no text, list its lessons")
    ls.add_argument("text", nargs="*")
    ls.set_defaults(run=_lesson)
    ad = sub.add_parser("auto-doors", help="let doors between two sessions of one shared project open by"
                        " themselves (on, the default) or go to the admin like other door requests (off)")
    ad.add_argument("state", choices=("on", "off"))
    ad.set_defaults(run=_auto_doors)
    md = sub.add_parser("manager-doors", help="let the manager open a door for a teammate's own request"
                        " (on, the default) or send each to the admin (off)")
    md.add_argument("state", choices=("on", "off"))
    md.set_defaults(run=_manager_doors)
    ot = sub.add_parser("open-team", help="let every team session see and message every other one"
                        " without doors (on, the default) or only through doors (off); no state: show it")
    ot.add_argument("state", nargs="?", choices=("on", "off"))
    ot.set_defaults(run=_open_team)
    st = sub.add_parser("shared-token", help="switch the old shared token (machines from before invites) on or off")
    st.add_argument("state", choices=("on", "off"))
    st.set_defaults(run=_shared_token)
    mc = sub.add_parser("machine", help="say who owns a machine, add a team machine, move one, hide a team"
                        " machine from a person, or show its GPU queue").add_subparsers(
        dest="machine_cmd", required=True, metavar="{owner,team,move,hide,show,gpu-queue}")
    mo = mc.add_parser("owner", help="make a person the owner of a machine")
    mo.add_argument("host", help="the machine's name (kaptyorka fleet list shows them)")
    mo.add_argument("person", help="the person's name")
    mo.set_defaults(run=_machine_owner)
    mt = mc.add_parser("team", help="add a team machine (one shared account everyone logs into);"
                                    " prints the join command to run there")
    mt.add_argument("name", nargs="?", help="a name for it, for example jetson-1")
    mt.add_argument("--from", dest="person", metavar="PERSON",
                    help="turn this existing person into a team machine instead, such as the"
                         " one the hub made for its own OS account; their machines stay")
    mt.add_argument("--undo", metavar="MACHINE",
                    help="turn a team machine back into a person (member role)")
    mt.set_defaults(run=_machine_team)
    mv = mc.add_parser("move", help="give a joined machine to another person, without joining again")
    mv.add_argument("device", help="the machine's name or id (kaptyorka people lists them)")
    mv.add_argument("person", help="the person who gets it")
    mv.set_defaults(run=_machine_move)
    mh = mc.add_parser("hide", help="hide a team machine and its sessions from one person")
    ms = mc.add_parser("show", help="show a hidden team machine to that person again")
    for m_ in (mh, ms):
        m_.add_argument("machine", help="the team machine's name")
        m_.add_argument("person", help="the person's name")
        m_.set_defaults(run=_machine_visible)
    mg = mc.add_parser("gpu-queue", help="show a computer's flock GPU share queue on Machines,"
                                         " and hold hub work there while it is full")
    mg.add_argument("machine", help="the computer's name (kaptyorka fleet list shows them)")
    mg.add_argument("lock", nargs="?", help="the queue's lock file, for example /srv/gpu.lock")
    mg.add_argument("--shares", type=int, default=10, help="how many shares the GPU has (10)")
    mg.add_argument("--off", action="store_true", help="stop reading the queue")
    mg.set_defaults(run=_machine_gpu_queue)
    sub.add_parser("who", help="list the agents on the team and what each is doing").set_defaults(run=_who)
    sub.add_parser("status", help="show whether this machine's bridge, the hub and the manager are running"
                   ).set_defaults(run=_status)
    sub.add_parser("page", help="open your own page on the hub (prints its private link)"
                   ).set_defaults(run=_page)
    # for status lines, set up by join; no help text keeps them out of the list
    hs = sub.add_parser("hub-state", description="print on, off or lost: whether a Claude Code session"
                        " is on the hub (for status lines; never waits on the network)")
    hs.add_argument("session_id", help="the Claude Code session id, or opencode:<session id>")
    hs.add_argument("seen_ms", nargs="?", help="OpenCode: when its window first showed the session (ms)")
    hs.set_defaults(run=_hub_state)
    sl = sub.add_parser("statusline", description="Claude Code status line: runs your own command"
                        " (after --) and adds the hub field; join sets it up")
    sl.add_argument("command", nargs=argparse.REMAINDER, help="-- and your own status line command")
    sl.set_defaults(run=_statusline)
    d = sub.add_parser("doctor", help="check this machine's setup; --fix repairs what it can")
    d.add_argument("--fix", action="store_true", help="re-wire failing tools and restart a stopped bridge")
    d.set_defaults(run=_doctor)
    bk = sub.add_parser("backup", help="send a copy of the hub's data to user@host:path (scp)")
    bk.add_argument("dest", metavar="user@host:path")
    bk.add_argument("--nightly", action="store_true", help="do it every day at 03:00")
    bk.set_defaults(run=_backup)
    rs = sub.add_parser("restore", help="put a backup file back (stop the hub first)")
    rs.add_argument("file", help="the backup file")
    rs.set_defaults(run=_restore)
    tl = sub.add_parser("tls", help="encrypted connections to this machine's hub: status, on, only, rotate, ca")
    tl.add_argument("action", choices=["status", "on", "only", "rotate", "ca"], nargs="?", default="status")
    tl.add_argument("--force", action="store_true", help="go on although some machines have not moved yet")
    tl.add_argument("--port", type=int, help="the https port for `on` (default: the hub's port + 1)")
    tl.set_defaults(run=_tls)
    fl = sub.add_parser("fleet", help="set up other machines over ssh, or list the team's machines")
    fl.set_defaults(run=_fleet_list)  # `kaptyorka fleet` alone lists the machines
    fs = fl.add_subparsers(dest="fleet_cmd", metavar="{add,list,rollout}")
    fa = fs.add_parser("add", help="install kaptyorka on other machines over ssh and join them as a person's")
    fa.add_argument("targets", nargs="+", metavar="user@host")
    fa.add_argument("--person", help="the person these machines belong to (default: you)")
    fa.add_argument("--key-from", help="file with one NAME=value line, sent to the bridge's environment")
    fa.set_defaults(run=_fleet_add)
    fs.add_parser("list", help="list the team's machines and who owns them").set_defaults(run=_fleet_list)
    fr = fs.add_parser("rollout", help="the staged update after the hub's own: status, go (update the rest now) or hold")
    fr.add_argument("action", choices=["status", "go", "hold"], nargs="?", default="status")
    fr.set_defaults(run=_fleet_rollout)
    lc = sub.add_parser("login-copy", help="copy this machine's Claude Code, Codex and OpenCode logins to another machine of yours over ssh")
    lc.add_argument("target", help="user@host")
    lc.add_argument("--tool", choices=["claude", "codex", "opencode"],
                    help="copy only this tool's login (default: every tool logged in here)")
    lc.add_argument("--force", action="store_true", help="replace a login that is already there")
    lc.set_defaults(run=_login_copy)
    rl = sub.add_parser("rules", help="upload the team rules and skills to the hub").add_subparsers(
        dest="rules_cmd", required=True, metavar="{push}")
    rp = rl.add_parser("push", help="upload a team rules folder: RULES.md and skills/*.md")
    rp.add_argument("dir", metavar="dir", help="the folder with RULES.md (and skills/)")
    rp.add_argument("--force", action="store_true", help="replace the hub's rules even if it has lines not in RULES.md")
    rp.set_defaults(run=_rules_push)
    m = sub.add_parser("mcp")
    m.add_argument("--workspace")
    m.set_defaults(run=_mcp)
    sub.add_parser("bridge").set_defaults(run=_bridge)
    hb = sub.add_parser("hub")  # Claude Code's /hub command
    hb.add_argument("words", nargs="*")
    hb.set_defaults(run=_hub)
    # for Claude inside an overnight session (the morning report, rule clashes): not listed
    on = sub.add_parser("overnight")
    ons = on.add_subparsers(dest="what", required=True)
    onn = ons.add_parser("note", help="note done, decision or skipped for the morning report")
    onn.add_argument("kind", choices=["done", "decision", "skipped"])
    onn.add_argument("text")
    onc = ons.add_parser("clash", help="a team or project rule forbade what the night rules allow")
    onc.add_argument("--scope", choices=["team", "project"], default="team")
    onc.add_argument("--rule", required=True, help="the rule's title")
    onc.add_argument("--class", dest="cls", default="other",
                     choices=["admin", "git", "delete", "hardware", "other"])
    ons.add_parser("status", help="whether overnight mode is on for this session")
    ons.add_parser("off", help="turn overnight mode off and write the morning report")
    on.set_defaults(run=_overnight)
    h = sub.add_parser("hook")
    h.add_argument("tool")
    h.add_argument("event")
    h.set_defaults(run=_hook)
    for admin in (i, pp, pr, pv, pl, pg, iv, *grants, pa, pe, px, gs, *gl_rest, st, mo, mt, mv, mh, ms):
        admin.add_argument("--hub-key", action="store_true", default=argparse.SUPPRESS,
                           help="on the hub machine: use the hub key (~/.kaptyorka/admin-token),"
                                " which has every admin right; only with this machine's own hub")
    argv = sys.argv[1:]
    for i, a in enumerate(argv[:-1]):  # `--cancel -abc`: a code may start with "-"
        if a == "--cancel" and argv[i + 1].startswith("-") and argv[i + 1] not in ("-h", "--help"):
            argv[i:i + 2] = ["--cancel=" + argv[i + 1]]
            break
    args = p.parse_args(argv)
    _USE_HUB_KEY["on"] = bool(getattr(args, "hub_key", False))
    sys.exit(args.run(args))
