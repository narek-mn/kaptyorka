import getpass
import os
import re
import socket
import sys
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from kaptyorka import http, paths, service
from kaptyorka.adapters.base import TOOL_NAMES


def install_bridge(exe: str, install=None, extra_env: Optional[dict] = None,
                   restart: bool = False, verbose: bool = True) -> Optional[bool]:
    """Install and start the bridge service. None after printing why if that failed; else whether
    anything changed (a new or rewritten unit, or one that was not running). restart: the
    config changed (another hub, token or name), so a running bridge is restarted even when its
    unit is the same: it reads the config only when it starts."""
    if os.environ.get("KAPTYORKA_SKIP_SERVICE") == "1":
        return False
    changed = False
    try:
        for line in (install or service.install)("kaptyorka-bridge", [exe, "bridge"],
                                                 keep_running=not restart,
                                                 env={"PATH": os.environ.get("PATH", ""), **(extra_env or {})}):
            if line.startswith("installed "):  # a unit file path means nothing to a newcomer
                changed = True
            elif verbose:
                print(f"bridge: {line}")
    except service.ServiceError as e:
        print(f"bridge service failed: {e}", file=sys.stderr)
        return None
    return changed


def _hub_json() -> dict:
    """What `kaptyorka start` saved about the hub this account runs; {} when none."""
    import json

    try:
        got = json.loads((paths.home() / "hub.json").read_text())
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


ENV_LINE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(.*)", re.S)


def read_env(text: str) -> dict:
    """NAME=value lines (from stdin) as a dict. Anything else is refused with ValueError;
    the message names the line number only, never the text (it may be a secret)."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    out = {}
    for n, line in enumerate(lines, 1):
        m = ENV_LINE.fullmatch(line)
        if not m:
            raise ValueError(f"bad --env-stdin line {n}")
        out[m.group(1)] = m.group(2)
    if not out:
        raise ValueError("bad --env-stdin line: nothing on stdin")
    return out


def redeem(url: str, name: str) -> Optional[Tuple[str, str, str, str]]:
    """Use an invite link: (hub, token, secret, person), or None after printing why it
    failed."""
    from kaptyorka import tls

    link, pin = tls.split_invite(url)  # an https hub's link ends in #sha256=<fingerprint>
    m = re.fullmatch(r"(https?://[^/\s]+)/i/([\w-]+)/?", link)
    if not m:
        print("that is not an invite link (expected http://<hub>/i/<code>)", file=sys.stderr)
        return None
    base, code = m.groups()
    pins = [pin] if pin and base.startswith("https://") else None
    try:
        host = socket.gethostname().split(".")[0]
        try:
            os_user = getpass.getuser()
        except Exception:
            os_user = ""
        status, body = http.request("POST", f"{base}/i/{code}", "", {
            "device_name": name, "host": host, "os_user": os_user}, pins=pins)
    except http.HubCertMismatch as e:
        print(f"{e}: the link's fingerprint does not match the hub; nothing was sent", file=sys.stderr)
        return None
    except http.HubUnreachable:
        print(http.unreachable(base), file=sys.stderr)
        return None
    if status != 200 or not isinstance(body, dict):
        why = {"no such invite": "it was cancelled, or it ran out (links last 7 days)",
               "invite already used": "it was already used (a link works once)"}
        said = body if isinstance(body, str) else f"the hub answered {status}"
        if said.startswith("this invite is for a personal laptop"):  # nothing was used
            print("this link is for a personal laptop: it is installed with the secure installer, not"
                  " kaptyorka join (README, \"Personal laptop\")", file=sys.stderr)
            return None
        print(f"this invite link did not work: {why.get(said, said)}; ask your admin for a new one",
              file=sys.stderr)
        return None
    return body.get("hub") or base, body["token"], body["secret"], str(body.get("person") or "")


def main(hub: str, token: str, name: str, adapters: Optional[list] = None,
         install=service.install, only: Optional[List[str]] = None,
         secret: Optional[str] = None, person: Optional[str] = None, env: Optional[dict] = None,
         first: Optional[bool] = None, moved: Optional[bool] = None,
         local_hub: Optional[Callable[[], Optional[bool]]] = None,
         stop_hub: Optional[Callable[[], object]] = None, pins: Optional[List[str]] = None,
         verbose: bool = False) -> int:
    """moved: the config named another hub, token or machine name before (the invite flow
    saves the new one before it gets here, so it says so itself). local_hub: this account's
    own hub service from an earlier `kaptyorka start` (service.is_active: None when not
    installed), stopped by stop_hub when the machine joins another hub; the real ones only
    with the real service layer."""
    hub = hub.strip()
    hub = (hub if "://" in hub else "http://" + hub).rstrip("/")
    token = token.strip().strip("'\"")
    if adapters is None:
        from kaptyorka.adapters import all_adapters
        adapters = all_adapters(print)
    valid = sorted(a.tool for a in adapters)
    for t in only or []:
        if t not in valid:
            print(f"unknown tool {t}; valid: {', '.join(valid)}", file=sys.stderr)
            return 2
    saved = paths.load_config()
    if pins is None and saved.get("hub", "").rstrip("/") == hub:  # a retry keeps what it pinned
        pins = saved.get("hub_pins") or None
    try:
        status, _ = http.request("GET", hub + "/api/feed", token, pins=pins if hub.startswith("https://") else [])
    except http.HubCertMismatch as e:
        print(f"{e}: nothing was sent", file=sys.stderr)
        return 1
    except http.HubUnreachable:
        print(http.unreachable(hub), file=sys.stderr)
        return 1
    if status == 401:
        print("the hub does not accept that token; check it with your admin", file=sys.stderr)
        return 1
    if status != 200:
        print(f"the hub at {hub} answered {status}, which is not what a kaptyorka hub says; check the address", file=sys.stderr)
        return 1
    exe = Path(sys.argv[0])
    # pipx's stable link survives a venv rebuild; any other path is resolved to the real file
    exe = str(exe if exe == Path.home() / ".local/bin/kaptyorka" else exe.resolve())
    done = [a for a in adapters if a.installed() and (not only or a.tool in only)]
    cfg = {"hub": hub, "token": token, "machine": name}
    if pins and hub.startswith("https://"):
        cfg["hub_pins"] = list(pins)
    if first is None:  # the invite flow saves the config before it gets here, so it says so itself
        first = not saved.get("token")
    if moved is None:
        moved = bool(saved.get("token")) and (saved.get("hub"), saved.get("token"),
                                              saved.get("machine")) != (hub, token, name)
    # keep the signing secret saved for this same token (a retry after a failed join)
    secret = secret or (saved.get("secret") if saved.get("token") == token else None)
    if secret:
        cfg["secret"] = secret
    # the person this device belongs to, from the invite: kept like the secret
    person = person or (saved.get("person") if saved.get("token") == token else None)
    if person:
        cfg["person"] = person
    if only:
        # the bridge drives only these; a later --only adds to the earlier ones
        cfg["tools"] = sorted(set(only) | set(paths.load_config().get("tools", [])))
    paths.save_config(cfg)
    rc = 0
    ok = []
    changed = []  # the tools whose files changed, and the bridge
    for a in done:
        try:
            lines = a.configure(exe)
        except Exception as e:
            print(f"{a.tool}: failed: {e}", file=sys.stderr)
            rc = 1
            continue
        ok.append(a)
        if lines:
            changed.append(a)
        for line in lines if verbose else []:  # the lines already name the tool ("Claude Code: ...")
            print(line if line.startswith(TOOL_NAMES.get(a.tool, "\0")) else f"{a.tool}: {line}")
    bridge = install_bridge(exe, install, env, restart=moved, verbose=verbose)
    if bridge is None:
        rc = 1
    elif verbose and moved and os.environ.get("KAPTYORKA_SKIP_SERVICE") != "1":
        print(f"bridge: restarted, so it reports to {hub}")
    real = install is service.install and os.environ.get("KAPTYORKA_SKIP_SERVICE") != "1"
    local_hub = local_hub or ((lambda: service.is_active("kaptyorka-hub")) if real
                              else (lambda: None))
    stop_hub = stop_hub or (lambda: service.stop("kaptyorka-hub"))
    # a team has one hub: joining another one switches off the hub `kaptyorka start` made here
    # (its data stays); the hub machine's own accounts joining their own hub keep it
    if local_hub() is not None and not paths.is_own_hub(hub, _hub_json()):
        try:
            stop_hub()
            print("stopped this machine's own hub (kaptyorka start had been run here); its data"
                  f" is kept in {paths.home()}")
        except service.ServiceError as e:
            print(f"could not stop this machine's own hub: {e}; run `kaptyorka stop --hub`",
                  file=sys.stderr)
    if not done:
        print(", ".join(f"{t} is not installed" for t in only) if only
              else "no supported agent tool found", file=sys.stderr)
        rc = 1
    notes = [a.restart_note for a in changed if a.restart_note]
    if verbose:
        for n in notes:
            print(f"restart: {n}")
        if changed or bridge:
            if not notes and ok:
                print("done, nothing to restart")
        elif not rc:
            print(f"already joined to {hub}; all set")
        if first:
            print(f"open your page: {hub}/#t={token}  (keep this link private: it signs you in)")
            print("open it again any time: kaptyorka page")
        return rc
    if not rc:   # short: what was done, then what to copy and paste
        print(f"joined {hub} as {name}" if changed or bridge or first else f"already joined to {hub}; all set")
        print("Next:", *[f"  restart: {n}" for n in notes], "  kaptyorka page      (opens your team page)", sep="\n")
        print("More detail: kaptyorka join -v   Help: kaptyorka --help")
    return rc
