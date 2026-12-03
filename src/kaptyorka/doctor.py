"""`kaptyorka doctor`: check this machine's setup, one line per check; --fix repairs the mechanical ones."""
import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional

from kaptyorka import http, paths, service
from kaptyorka.adapters.base import is_our_hook

BRIDGE = "kaptyorka-bridge"
HUB = "kaptyorka-hub"


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""
    fix: Optional[str] = None
    info: str = ""  # shown as a note, never a failure


def _json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _has_hooks(hooks: object, tool: str, events: tuple, nested: bool) -> bool:
    """Every (hook event, our command name) in events has one of our commands in hooks."""
    if not isinstance(hooks, dict):
        return False
    for event, name in events:
        entries = hooks.get(event)
        if not isinstance(entries, list):
            return False
        found = False
        for e in entries:
            if not isinstance(e, dict):
                continue
            cmds = [h.get("command", "") for h in e.get("hooks", []) if isinstance(h, dict)] \
                if nested and isinstance(e.get("hooks"), list) else [] if nested else [e.get("command", "")]
            found = found or any(is_our_hook(c, tool, (name,)) for c in cmds)
        if not found:
            return False
    return True


def _mcp_entry(servers: object) -> bool:
    return isinstance(servers, dict) and isinstance(servers.get("kaptyorka"), dict)


def tool_configured(adapter, home: Path) -> bool:
    """Read-only mirror of `configure`: our MCP entry and, where the tool has them, our hooks."""
    tool = adapter.tool
    if tool == "claude-code":
        hooks = _json(home / ".claude" / "settings.json").get("hooks")
        from kaptyorka.adapters.claude import HOOKS

        return (_mcp_entry(_json(home / ".claude.json").get("mcpServers"))
                and _has_hooks(hooks, tool, HOOKS, True))
    if tool == "opencode":
        conf = home / ".config" / "opencode"
        return (_mcp_entry(_json(conf / "opencode.json").get("mcp"))
                and (conf / "plugins" / "kaptyorka.js").exists())
    if tool == "codex":
        from kaptyorka.adapters.codex import EVENTS, codex_home

        conf = codex_home(home)
        try:
            toml = (conf / "config.toml").read_text()
        except OSError:
            return False
        return ("[mcp_servers.kaptyorka]" in toml
                and _has_hooks(_json(conf / "hooks.json").get("hooks"), tool, EVENTS, True))
    if tool == "cursor":
        return (_mcp_entry(_json(home / ".cursor" / "mcp.json").get("mcpServers"))
                and _has_hooks(_json(home / ".cursor" / "hooks.json").get("hooks"), tool,
                               (("stop", "stop"), ("postToolUse", "tool")), False))
    if tool == "kimi":
        from kaptyorka.adapters.kimi import configured

        return configured(home)
    return False


def hub_installed(adapter, home: Path) -> bool:
    """Read-only: the tool's /hub command and its hub indicator are in place (see README, /hub)."""
    tool = adapter.tool
    if tool == "claude-code":
        from kaptyorka.adapters.claude import COMMAND_MARK, _our_status

        line = _json(home / ".claude" / "settings.json").get("statusLine")
        return (_marked(home / ".claude" / "commands" / "hub.md", COMMAND_MARK)
                and isinstance(line, dict) and _our_status(line.get("command")))
    if tool == "opencode":
        from kaptyorka.adapters.opencode import COMMAND_MARK, TUI_DIR, TUI_MARK, major

        conf = home / ".config" / "opencode"
        if major() >= 2:  # the TUI plugin has /hub and the indicator; the server plugin the brief
            return (_marked(conf / "plugins" / TUI_DIR / "tui.js", TUI_MARK)
                    and _marked(conf / "plugins" / "kaptyorka.js", 'id: "kaptyorka"'))
        return (_marked(conf / "commands" / "hub.md", COMMAND_MARK)
                and _marked(conf / "plugins" / "kaptyorka.js", "kaptyorka hub"))
    if tool == "codex":
        from kaptyorka.adapters.codex import SKILL_MARK, codex_home

        return _marked(codex_home(home) / "skills" / "hub" / "SKILL.md", SKILL_MARK)
    if tool == "cursor":
        from kaptyorka.adapters.cursor import SKILL_MARK

        return (_marked(home / ".cursor" / "skills" / "hub" / "SKILL.md", SKILL_MARK)
                and _has_hooks(_json(home / ".cursor" / "hooks.json").get("hooks"), tool,
                               (("beforeSubmitPrompt", "prompt"),), False))
    return True


def _marked(path: Path, mark: str) -> bool:
    try:
        return mark in path.read_text()
    except OSError:
        return False


def _tmux(run: Callable, platform: str) -> Check:
    install = "brew install tmux" if platform == "darwin" else "sudo apt install -y tmux"
    try:
        ok = run(["tmux", "-V"], capture_output=True, text=True).returncode == 0
    except OSError:
        ok = False
    return Check("tmux", ok, "" if ok else "not installed", None if ok else install)


def _service(name: str, label: str, run: Callable, platform: str) -> Check:
    active = service.is_active(name, run=run, platform=platform)
    if active:
        return Check(label, True)
    if platform != "darwin" and not service.user_bus_ok(run):
        return Check(label, False, "no systemd user session in this shell (as after sudo or su)",
                     "log in as this user directly (SSH or the desktop), then kaptyorka doctor")
    if active is None:
        return Check(label, False, "not installed", "kaptyorka join" if name == BRIDGE else "kaptyorka start")
    return Check(label, False, "stopped", "kaptyorka doctor --fix" if name == BRIDGE else "kaptyorka start")


def checks(cfg: dict, adapters: list, home: Path, run: Callable = subprocess.run,
           platform: str = sys.platform) -> List[Check]:
    joined = bool(cfg.get("hub") and cfg.get("token"))
    if not joined:  # one line: every other check would only repeat it
        return [Check("config", False, "not joined", "kaptyorka join <invite link>")]
    out: List[Check] = [Check("config", True)]
    try:
        status, _ = http.request("GET", cfg["hub"] + "/api/me", cfg["token"], timeout=5)
    except http.HubUnreachable:
        reach = Check("hub reachable", False, f"no answer from {cfg['hub']}",
                      "is the hub running? On the hub machine: kaptyorka start")
        token = Check("token valid", False, "hub unreachable")  # the fix is on the line above
    else:
        reach = Check("hub reachable", True)
        if status == 200:
            token = Check("token valid", True)
        elif status == 401:
            token = Check("token valid", False, "hub answered 401",
                          "ask your admin for a new invite link, then: kaptyorka join <link>")
        else:
            token = Check("token valid", False, f"hub answered {status}", "kaptyorka join")
    out += [reach, token, _service(BRIDGE, "bridge service", run, platform)]
    hub_json = paths.home() / "hub.json"
    if hub_json.exists() and paths.is_own_hub(cfg["hub"], _json(hub_json)):
        out.append(_service(HUB, "hub service", run, platform))
    out.append(_tmux(run, platform))
    chosen = cfg.get("tools")  # the tools this machine joined with; others are left out on purpose
    for a in adapters:
        if a.installed() and (not chosen or a.tool in chosen):
            ok = tool_configured(a, home)
            out.append(Check(f"tool: {a.tool}", ok, "" if ok else "not wired to kaptyorka",
                             None if ok else "kaptyorka join"))
            if ok:
                hub = hub_installed(a, home)
                out.append(Check(f"tool: {a.tool} /hub", hub,
                                 "" if hub else "the /hub command or the hub indicator is missing",
                                 None if hub else "kaptyorka doctor --fix"))
            if a.tool == "opencode":
                out.append(_opencode_server())
            out.append(_internals(a.tool, home, run))
            if a.tool != "claude-code":
                out.append(Check(f"tool: {a.tool} overnight", True,
                                 info="not yet: overnight mode works in Claude Code only"))
    return out


def _internals(tool: str, home: Path, run: Callable) -> Check:
    """The tool's undocumented internals kaptyorka reads (compat.py), its cheap probes only:
    nothing is started. A probe with no evidence now (no live session) is a note."""
    from kaptyorka import compat

    res = compat.cheap([tool], compat.Ctx(home, run))
    broken = [f"{compat.BY_ID[i].broken} ({compat.BY_ID[i].off})"
              for i, (s, _) in res.items() if s == compat.BROKEN]
    unknown = [i.split(".", 1)[1] for i, (s, _) in res.items() if s == compat.UNKNOWN]
    note = ("not checked now: " + ", ".join(unknown)) if unknown else ""
    if broken:
        return Check(f"tool: {tool} internals", False, "; ".join(broken),
                     "a tool update changed them: tell your admin (kaptyorka's compatibility test)",
                     info=note)
    return Check(f"tool: {tool} internals", True, info=note)


def _opencode_server() -> Check:
    """A running OpenCode TUI the bridge cannot reach (V1: no --port; V2: no background
    service) gets nothing pushed. Only the person can restart it; --fix never kills it."""
    from kaptyorka.adapters.opencode import deaf_tuis, major

    try:
        v2 = major() >= 2
        deaf = deaf_tuis(v2)
    except Exception:
        v2, deaf = False, []
    if not deaf:
        return Check("opencode server", True, info=_opencode_versions())
    n = len(deaf)
    windows = f" ({n} windows)" if n > 1 else ""
    if v2:
        return Check("opencode server", False,
                     "OpenCode 2 is running without its background service, so the hub can't"
                     " reach it" + windows,
                     "run `opencode service start`, then restart OpenCode without --standalone")
    return Check("opencode server", False,
                 "OpenCode is running without its local server, so the hub can't reach it"
                 + windows, "close it and start it again from a new terminal")


def _opencode_versions() -> str:
    """A note when the V2 service that serves this machine's sessions (the desktop app's own
    one, for example) is another version than the `opencode` on PATH: kaptyorka's OpenCode 2
    support was checked against 2.3.2 only."""
    from kaptyorka.adapters.opencode import service, service_version, version

    try:
        svc = service()
        served = service_version(svc) if svc else None
        cli = version() if served else None
    except Exception:
        return ""
    if not served or served == cli:
        return ""
    return (f"OpenCode sessions here run on its service {served}, but `opencode` on PATH is "
            f"{cli or 'missing'}; kaptyorka was checked against OpenCode 2.3.2. Nothing to do; "
            "tell your admin if OpenCode sessions go missing from the hub")


def _show(results: List[Check]) -> None:
    for c in results:
        if c.ok and c.info:
            print(f"note {c.name}: {c.info}")
        elif c.ok:
            print(f"ok   {c.name}")
        elif c.name == "config":
            print(f"{c.detail}: {c.fix}")
        else:
            print(f"FAIL {c.name}: {c.detail}" + (f" -> {c.fix}" if c.fix else ""))


def run(cfg: dict, fix: bool = False, adapters: Optional[list] = None, home: Optional[Path] = None,
        run: Callable = subprocess.run, platform: str = sys.platform, exe: Optional[str] = None) -> int:
    if adapters is None:
        from kaptyorka.adapters import all_adapters
        adapters = all_adapters(print)
    home = home or Path.home()
    results = checks(cfg, adapters, home, run, platform)
    if fix and not all(c.ok for c in results):
        exe = exe or str(Path(sys.argv[0]).resolve())
        failing = {c.name: c for c in results if not c.ok}
        for a in adapters:
            if f"tool: {a.tool}" in failing:
                for line in a.configure(exe):
                    print(line)
            elif f"tool: {a.tool} /hub" in failing and hasattr(a, "install_hub"):
                for line in a.install_hub(exe):
                    print(line)
        if "bridge service" in failing and failing["bridge service"].detail == "stopped":
            try:
                for line in service.restart(BRIDGE, run=run, platform=platform):
                    print(line)
            except service.ServiceError as e:
                print(f"{BRIDGE}: {e}", file=sys.stderr)
        results = checks(cfg, adapters, home, run, platform)
    _show(results)
    return 0 if all(c.ok for c in results) else 1
