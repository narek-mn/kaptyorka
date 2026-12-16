"""OpenCode: sessions and push through its local server.

V1: each TUI runs its own server, but only when started with `--port` (OpenCode 1.19 reads
`server.port` from opencode.json for `opencode serve` and `web` only, never for the TUI). So
kaptyorka installs a small `opencode` wrapper in ~/.local/bin, ahead of the real binary on
PATH, that adds `--port 0`; where it cannot, the older shell alias does it for new terminals.
V2: one shared background service, found through its service.json; the TUI is only a client
of it. Its `/hub` and hub indicator come from a TUI plugin (TUI_V2), since only the TUI can
show anything and knows which session is open. The same plugin notes that session in
~/.kaptyorka/opencode-open/<TUI pid>.json, which the bridge lists: the service's session list
alone cannot tell two windows in one folder apart, nor a resumed old session from a stale one.

Checked against OpenCode's own source (github.com/sst/opencode, tags v1.19.6 and v2.3.2):
- V2 service registration: packages/client/src/effect/service.ts:142-148 (url, pid, password;
  Basic auth user "opencode", service-probe.ts:52), file name service.json in the state dir
  (packages/cli/src/services/service-config.ts:41-44,116-131). A TUI uses a private server
  instead only with --standalone or `disabled` in the service config
  (packages/cli/src/services/server-connection.ts:51-53).
- V2 routes: GET /api/session (directory, limit, order) and POST /api/session/:id/prompt
  (text, delivery, resume): packages/protocol/src/groups/session.ts:128,342-352.
- V2 plugins: a .js file in plugins/ is a server plugin only (packages/core/src/plugin/
  source-directory.ts:23-24, module.ts:114-118); a TUI part must be a folder with tui.js, which
  the server leaves to the TUI (packages/core/src/config/plugin/source.ts:170-172,
  packages/plugin/src/host.ts:56-58, packages/tui/src/plugin/discovery.ts:24-53).

V2 sessions with no TUI window (the desktop app, locally or over SSH, or the web app: clients of
the service with no process on this machine) are listed from the service alone, see
_v2_unclaimed. Checked in tags v2.3.2 and v2.4.1: the service does not know which client has
which session open, nor which clients are connected. No route says so (packages/protocol/src/
groups/*.ts); its event feed keeps subscribers as anonymous queues (packages/server/src/
event-feed.ts:39); POST /api/session/:id/view only marks an idle transition as seen
(packages/core/src/session/session.ts:55-64). So the fallback rule is used.
"""
import base64
import re
import http.client
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import replace
from pathlib import Path
from typing import Callable, Dict, List, Optional

from kaptyorka.adapters import orca
from kaptyorka.adapters.base import (DeliveryError, Session, add_alias, login_output, merge_json,
                                     remove_alias, write_atomic)

TIMEOUT_S = 5
EXIT_WAIT_S = 5  # end(): how long a signalled window has to exit before "not closed"
V2_LOGIN_TIMEOUT_S = 15  # `auth list --standalone` starts a private server first
ALIAS = "alias opencode='opencode --port 0'"
SESSION_ID = re.compile(r"^ses_[A-Za-z0-9]+$")  # OpenCode's own ids: "ses_" + base62
WRAPPER_MARK = "kaptyorka-opencode-wrapper"
WRAPPER = """#!/bin/sh
# %(mark)s: starts the OpenCode TUI with its local server (--port 0), so the kaptyorka hub
# can reach its sessions. Written by `kaptyorka join`; `kaptyorka leave` removes it.
real=%(real)s
if [ ! -x "$real" ]; then  # moved or reinstalled: the next opencode on PATH that is not this
  real=""
  here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
  old_ifs=$IFS; IFS=:
  for d in $PATH; do
    [ -n "$d" ] && [ -x "$d/opencode" ] || continue
    [ "$(CDPATH= cd -- "$d" 2>/dev/null && pwd -P)" = "$here" ] && continue
    grep -q %(mark)s "$d/opencode" 2>/dev/null && continue
    real="$d/opencode"; break
  done
  IFS=$old_ifs
  [ -n "$real" ] || { echo "opencode: not found (kaptyorka's wrapper in $here)" >&2; exit 127; }
fi
case "${1-}" in
  ""|-*) ;;
  *) [ -d "$1" ] || exec "$real" "$@" ;;  # a subcommand (run, serve, auth...): as it is
esac
for a in "$@"; do
  case "$a" in --port|--port=*|--hostname|--hostname=*|--mini) exec "$real" "$@" ;; esac
done
exec "$real" --port 0 "$@"
"""
LIMIT_JS = """\
// A usage or rate limit stopped a session: `kaptyorka hook opencode failure` tells the hub
// (session_end.py), once per session in 10 minutes. Only limits: an abort (Esc) is an error too.
const LIMIT = /usage limit|rate.?limit|quota|too many requests|429|insufficient.?(credit|balance)/i;
const told = {};
const limit = (sessionID, error, cwd) => {
  let text = "";
  try { text = typeof error === "string" ? error : JSON.stringify(error); } catch {}
  if (!sessionID || !LIMIT.test(text) || Date.now() - (told[sessionID] || 0) < 600000) return;
  told[sessionID] = Date.now();
  try {
    const child = execFile(KAPTYORKA, ["hook", "opencode", "failure"], { cwd, timeout: 4000,
      env: { ...process.env, KAPTYORKA_OPENCODE_SESSION: sessionID } }, () => {});
    child.stdin.on("error", () => {});
    child.stdin.end(JSON.stringify({ session_id: sessionID, cwd, error: "rate_limit",
      error_details: text.slice(0, 600) }));
  } catch {}
};
"""
PLUGIN = """\
// kaptyorka: adds the team brief to every OpenCode chat. Written by `kaptyorka join`.
import { execFile } from "node:child_process";
import { promisify } from "node:util";
const exec = promisify(execFile);
const KAPTYORKA = %s;
export const Kaptyorka = async ({ directory, client }) => {
  const brief = {};
  const run = async (sessionID, args, ms = 4000, input = "") => {
    const p = exec(KAPTYORKA, args, { cwd: directory, timeout: ms,
      env: { ...process.env, KAPTYORKA_OPENCODE_SESSION: sessionID } });
    p.child.stdin.on("error", () => {});  // it may exit before reading: no EPIPE crash
    p.child.stdin.end(input || undefined);
    return (await p).stdout.trim();
  };
  const hook = async (sessionID, event, prompt = "") => {  // the prompt's text: hub hints
    try {
      return await run(sessionID, ["hook", "opencode", event], 4000, JSON.stringify({ prompt }));
    } catch {
      return "";
    }
  };
  // /hub: `kaptyorka hub [on|off|team [project|off]]` for this session, shown as a toast and as the command's text
  const hub = async (sessionID, words) => {
    let line, ok = true;
    try {
      line = await run(sessionID, ["hub", ...words], words[0] === "team" ? 8000 : 4000);  // a join waits for the hub
    } catch (e) {
      line = String(e.stdout || "").trim() || "kaptyorka: /hub did not run";
      ok = false;
    }
    try {
      await client.tui.showToast({ body: { title: "kaptyorka hub", message: line, duration: 8000,
        variant: !ok ? "error" : /off the hub/.test(line) ? "warning" : "success" } });
    } catch {}
    return line;
  };
  return {
    "chat.message": async (input, output) => {
      const text = ((output && output.parts) || []).filter((p) => p.type === "text").map((p) => p.text).join("\\n");
      brief[input.sessionID] = await hook(input.sessionID, input.sessionID in brief ? "prompt" : "start", text);
    },
    "experimental.chat.system.transform": async (input, output) => {
      if (brief[input.sessionID]) output.system.push(brief[input.sessionID]);
    },
    "command.execute.before": async (input, output) => {
      if (input.command !== "hub") return;
      const line = await hub(input.sessionID, String(input.arguments || "").split(/\\s+/).filter(Boolean));
      for (const part of output.parts)
        if (part.type === "text") part.text = line + "\\n\\n" + SAY;
    },
    event: async ({ event }) => {  // a new chat says whether it is on the hub
      const info = event.type === "session.created" ? event.properties.info : null;
      if (info && !info.parentID) await hub(info.id, []);
      if (event.type === "session.error" && event.properties && event.properties.sessionID)
        limit(event.properties.sessionID, event.properties.error, directory);
    },
  };
};
const SAY = "Tell the user the line above, word for word, and nothing else.";
""" + LIMIT_JS
COMMAND_MARK = "<!-- written by kaptyorka; it rewrites this file -->"
COMMAND = f"""\
---
description: Show or switch whether this session is on the kaptyorka hub ([on|off|team [project|off]])
---
{COMMAND_MARK}
kaptyorka: /hub did not run, because kaptyorka's OpenCode plugin did not answer. Restart
OpenCode.

Tell the user the line above, word for word, and nothing else.
"""
PLUGIN_V2 = """\
// kaptyorka: adds the team brief to every OpenCode chat. Written by `kaptyorka join`.
import { execFile } from "node:child_process";
import { promisify } from "node:util";
const exec = promisify(execFile);
const KAPTYORKA = %s;
export default {
  id: "kaptyorka",
  setup: async (ctx) => {
    const brief = {};
    const directory = ctx.location.directory;
    const hook = async (sessionID, event, prompt = "") => {  // the prompt's text: hub hints
      try {
        const run = exec(KAPTYORKA, ["hook", "opencode", event], { cwd: directory, timeout: 4000,
          env: { ...process.env, KAPTYORKA_OPENCODE_SESSION: sessionID } });
        run.child.stdin.on("error", () => {});
        run.child.stdin.end(JSON.stringify({ prompt }));
        return (await run).stdout.trim();
      } catch {
        return "";
      }
    };
    await ctx.session.hook("prompt", async (event) => {
      const p = event.prompt;
      const text = typeof p === "string" ? p : (p && typeof p.text === "string" ? p.text : "");
      brief[event.sessionID] = await hook(event.sessionID, event.sessionID in brief ? "prompt" : "start", text);
    });
    await ctx.session.hook("context", async (event) => {
      if (brief[event.sessionID]) event.system.push({ type: "text", text: brief[event.sessionID] });
    });
    // OpenCode 2.3.2's `retry` hook gets each failed model call's error; its decision is kept
    await ctx.session.hook("retry", async (event) => { limit(event.sessionID, event.error, directory); });
  },
};
""" + LIMIT_JS


TUI_MARK = "kaptyorka-opencode-tui"
TUI_DIR = "kaptyorka-hub"  # ~/.config/opencode/plugins/<this>/tui.js: a TUI-only plugin folder
# OpenCode 2's TUI plugin API, sst/opencode v2.3.2 packages/plugin/src/tui/context.ts:
# keymap.layer with a `slash` command (407-432; a slash command with `arguments` runs before
# the server's commands, packages/tui/src/component/prompt/index.tsx:1136-1149), ui.toast
# (271-283), ui.slot "prompt.footer.status" (191-201, 540), storage.memory (31-51) and
# data.on (63-66). A slot renders OpenTUI elements: createElement/insert/effect/setProp from
# @opentui/solid 0.8.4 (what its JSX compiles to). OpenCode's Bun build provides that module to
# plugins (@opentui/solid scripts/runtime-plugin-support-configure.js); its Node build does
# not (packages/tui/src/plugin/runtime-plugin-support.node.ts), so there it is toasts only.
TUI_V2 = """\
// %(mark)s: /hub and the hub indicator in OpenCode 2's terminal UI. Written by
// `kaptyorka join`; `kaptyorka leave` removes it.
import { execFile } from "node:child_process";
import { mkdirSync, renameSync, unlinkSync, writeFileSync } from "node:fs";
const KAPTYORKA = %(exe)s;
const OPEN = %(open)s;  // the bridge reads <this>/<pid>.json: which session this window shows
const LABEL = { on: "hub", off: "hub off", lost: "hub \\u2717" };
const run = (args, sessionID, cwd, ms) => new Promise((resolve) => {
  try {
    const child = execFile(KAPTYORKA, args, { cwd, timeout: ms,
      env: { ...process.env, KAPTYORKA_OPENCODE_SESSION: sessionID } },
      (err, stdout) => resolve({ ok: !err, out: String(stdout || "").trim() }));
    if (child.stdin) child.stdin.end();
  } catch {
    resolve({ ok: false, out: "" });
  }
});
export default {
  id: "kaptyorka.hub",
  setup: async (ctx) => {
    const [state, setState] = ctx.storage.memory("state", { initial: { words: {} } });
    const seen = {};  // session id -> when this window first showed it (ms)
    let shown = "", solid = null;
    const where = (sid) => {
      const s = ctx.data.session.get(sid);
      return (s && s.location && s.location.directory) || (ctx.location && ctx.location.directory)
        || process.cwd();
    };
    const refresh = async (sid) => {  // on, off or lost, as in Claude Code's status line
      const r = await run(["hub-state", "opencode:" + sid, String(seen[sid] || Date.now())], sid,
        where(sid), 4000);
      setState((d) => { d.words[sid] = r.ok ? r.out : ""; });
    };
    // `kaptyorka hub [on|off|team [project|off]]` for this session, shown as a toast
    const hub = async (sid, words) => {
      const r = await run(["hub", ...words], sid, where(sid), words[0] === "team" ? 8000 : 4000);
      const line = r.out || "kaptyorka: /hub did not run";
      ctx.ui.toast.show({ title: "kaptyorka hub", message: line, duration: 8000,
        variant: !r.ok ? "error" : /off the hub/.test(line) ? "warning" : "success" });
      if (solid) refresh(sid);
    };
    // Which session this window shows, for the bridge: OpenCode lists sessions but not which
    // window has which open, so two windows in one folder would look like one.
    const mine = OPEN + "/" + process.pid + ".json";
    let wrote = null;
    const note = () => {
      let sid = "";
      try {
        const r = ctx.ui.router.current();
        if (r && r.type === "session") sid = r.sessionID;
        if (sid && ctx.data.session.root) sid = ctx.data.session.root(sid) || sid;  // a subagent's chat
      } catch {}
      if (sid === wrote) return;
      try {
        mkdirSync(OPEN, { recursive: true, mode: 0o700 });
        writeFileSync(mine + ".tmp", JSON.stringify({ session: sid, directory: sid ? where(sid) : "" }));
        renameSync(mine + ".tmp", mine);
        wrote = sid;
      } catch {}
    };
    const drop = () => { try { unlinkSync(mine); } catch {} };
    note();
    const watch = setInterval(note, 2000);
    if (watch.unref) watch.unref();
    process.on("exit", drop);
    const stop = () => { clearInterval(watch); process.off("exit", drop); drop(); };
    ctx.keymap.layer(() => ({
      mode: "global",
      commands: [{
        id: "kaptyorka.hub",
        title: "kaptyorka hub",
        description: "Show or switch whether this session is on the kaptyorka hub ([on|off|team [project|off]])",
        slash: { name: "hub", arguments: true },
        run: async (input) => {
          const route = ctx.ui.router.current();
          if (route.type !== "session") {
            ctx.ui.toast.show({ title: "kaptyorka hub", variant: "warning",
              message: "kaptyorka: start a chat first; /hub works for one session" });
            return;
          }
          await hub(route.sessionID, String(input || "").split(/\\s+/).filter(Boolean));
        },
      }],
    }));
    try {
      solid = await import("@opentui/solid");
    } catch {}
    if (!solid || !solid.createElement || !solid.insert || !solid.effect || !solid.setProp) {
      solid = null;  // no OpenTUI for plugins here: a new chat says whether it is on the hub
      const off = ctx.data.on("session.created", (event) => {
        const info = event.data || {};
        const route = ctx.ui.router.current();
        if (!info.parentID && route.type === "session" && route.sessionID === info.sessionID)
          hub(info.sessionID, []);
      });
      return () => { off(); stop(); };
    }
    const text = ctx.theme && ctx.theme.text;
    const color = (word) => !text ? undefined : word === "on" ? text.feedback.success.base
      : word === "lost" ? text.feedback.warning.base : text.muted;
    ctx.ui.slot({
      append: "prompt.footer.status",
      render: (input) => {
        const word = () => {
          const sid = input.sessionID;
          if (!sid) return "";
          if (!(sid in seen)) {
            seen[sid] = Date.now();
            refresh(sid);
          }
          shown = sid;
          return state.words[sid] || "";
        };
        const el = solid.createElement("text");
        solid.setProp(el, "flexShrink", 0);
        solid.effect(() => solid.setProp(el, "fg", color(word())));
        solid.insert(el, () => LABEL[word()] || "");
        return el;
      },
    });
    const timer = setInterval(() => { if (shown) refresh(shown); }, 15000);
    return () => { clearInterval(timer); stop(); };
  },
};
"""


def valid_id(sid: object) -> bool:
    """An OpenCode session id as OpenCode makes them (ses_...); anything else (a made-up
    KAPTYORKA_OPENCODE_SESSION) never becomes an identity no server could deliver to."""
    return isinstance(sid, str) and SESSION_ID.match(sid) is not None


def version() -> Optional[str]:
    """`opencode --version` of the opencode on PATH ("2.3.2"); None if it cannot be read."""
    try:
        r = subprocess.run(["opencode", "--version"], capture_output=True, text=True,
                           timeout=TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"\d+\.\d+(?:\.\d+)?", r.stdout)
    return m.group(0) if m else None


def major() -> int:
    """OpenCode's major version from `opencode --version`; 1 if it cannot be read."""
    v = version()
    return int(v.split(".")[0]) if v else 1


def _service_file() -> Path:
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "opencode"
    return state / "service.json"


def service_version(svc: Optional[Dict[str, str]] = None) -> Optional[str]:
    """The running V2 service's own version: service.json's "version" (written by the service,
    packages/client/src/effect/service.ts:142-148 in v2.3.2 and v2.4.1), else GET /api/info's
    "version" (packages/protocol/src/groups/server.ts:5-6). None if neither says."""
    try:
        v = json.loads(_service_file().read_text()).get("version")
        if isinstance(v, str) and v:
            return v
    except (OSError, ValueError, AttributeError):
        pass
    svc = svc or service()
    if not svc:
        return None
    try:
        status, data = _v2_call(svc, "GET", "/api/info")
    except (OSError, ValueError, http.client.HTTPException):
        return None
    v = data.get("version") if status == 200 and isinstance(data, dict) else None
    return v if isinstance(v, str) and v else None


def service() -> Optional[Dict[str, str]]:
    """The V2 background service's address and auth header, from its service.json; None if
    no V2 service runs."""
    try:
        info = json.loads(_service_file().read_text())
        url = info["url"].rstrip("/")
        if info.get("pid"):
            os.kill(int(info["pid"]), 0)  # a file left by a service that has stopped
    except PermissionError:
        pass  # alive, run by another user
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    token = base64.b64encode(f"opencode:{info.get('password') or ''}".encode()).decode()
    return {"url": url, "Authorization": f"Basic {token}"}


def _v2_call(svc: Dict[str, str], method: str, path: str, body: Optional[dict] = None,
             timeout: float = TIMEOUT_S):
    """(status, decoded JSON or None) from the V2 service; raises OSError if unreachable."""
    headers = {"Authorization": svc["Authorization"]}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(svc["url"] + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        e.close()
        return e.code, None


def _v2_newest(svc: Dict[str, str], pid: int, cwd: str,
               skip: frozenset = frozenset()) -> Optional[str]:
    """Like _newest, for a V2 TUI: its folder's newest top-level session since it started (not
    one in skip, the keys other windows have open). Only a guess: kaptyorka's TUI plugin says
    exactly (_opened); this is for a window that has no note yet. Same response in OpenCode
    v2.2.5 and v2.3.2: {"data": [...], "cursor": ...}, each with id, parentID for a subagent,
    location.directory, time.created/updated (ms), plus fields not used here."""
    since = _started_ms(pid)
    status, data = _v2_call(svc, "GET", "/api/session?" + urllib.parse.urlencode(
        {"directory": cwd, "limit": 20, "order": "desc"}))
    rows = data.get("data") if status == 200 and isinstance(data, dict) else None
    here = [s for s in rows or [] if not s.get("parentID") and f"opencode:{s.get('id')}" not in skip
            and (s.get("location") or {}).get("directory", cwd) == cwd
            and s.get("time", {}).get("updated", 0) >= since]
    if not here:
        return None
    return "opencode:" + max(here, key=lambda s: s.get("time", {}).get("updated", 0))["id"]


OPEN_S = 30 * 60  # a V2 session with no TUI counts as open this long after its last step


def _v2_unclaimed(svc: Dict[str, str], skip: frozenset) -> "List[tuple]":
    """(key, directory, time.updated, running a turn, title) of each V2 session open in the service with no TUI window claiming it
    (not in skip): the desktop or web app's. The service cannot say which sessions a client
    has open (module docstring), so the fallback rule: a top-level session (no parentID), not
    archived, that runs a turn now or took a step in the last OPEN_S. A session that registered
    itself through the shim is in this list with no record of its own: a hub tool call is a
    step of a turn, which moves time.updated (activity()).
    Sources, the same in v2.3.2 and v2.4.1: GET /api/session takes limit and order and, with
    no directory, lists every folder (packages/protocol/src/groups/session.ts:114-129,
    packages/schema/src/session.ts:74-109), newest time.updated first (packages/core/src/
    session/store.ts:156-157 in v2.3.2, 157 in v2.4.1); each row has parentID, location and
    time.updated/archived (packages/core/src/session/info.ts:52-58). GET /api/session/active
    names the sessions running a turn in this service process right now (packages/protocol/
    src/groups/session.ts:43-45,225-234; packages/server/src/handlers/session.ts:158-163):
    busy from it, the service's own live answer, rather than from stored time.busy/idle."""
    status, data = _v2_call(svc, "GET", "/api/session?" + urllib.parse.urlencode(
        {"limit": 100, "order": "desc"}))
    rows = data.get("data") if status == 200 and isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []
    try:
        status, act = _v2_call(svc, "GET", "/api/session/active")
        live = act.get("data") if status == 200 and isinstance(act, dict) else None
        running = set(live) if isinstance(live, dict) else set()
    except (OSError, ValueError, TypeError, AttributeError, http.client.HTTPException):
        running = set()  # an older service without the route: the time rule alone
    since = time.time() * 1000 - OPEN_S * 1000
    let_go = _closed_since()  # a window closed it, or moved on: not an app's until it moves again
    out = []
    for s in rows:
        if not isinstance(s, dict):
            continue
        sid, t = s.get("id"), s.get("time") if isinstance(s.get("time"), dict) else {}
        d = (s.get("location") or {}).get("directory") if isinstance(s.get("location"), dict) else None
        upd = t.get("updated")
        recent = isinstance(upd, (int, float)) and not isinstance(upd, bool) and upd >= since
        if sid in let_go and not (sid in running or (recent and upd > let_go[sid])):
            continue
        if (valid_id(sid) and not s.get("parentID") and not t.get("archived")
                and isinstance(d, str) and d and f"opencode:{sid}" not in skip
                and (recent or sid in running)):
            out.append((f"opencode:{sid}", d, upd, sid in running, session_title(s.get("title"))))
    return out


def activity(updated, busy: bool) -> "tuple[Optional[float], str, Optional[float]]":
    """(idle_s, activity, write_s) of a session from its `time.updated` (ms) and whether a turn
    runs. Checked on OpenCode 1.19.5 and 2.3.2: `updated` moves with each step of a turn (a
    message, a tool starting or ending) and stays still while the session is idle and while
    one tool runs long, so it is the session's own last write, like a Claude Code transcript's
    last real line (stuck.py judges "busy with no new step" from it)."""
    if isinstance(updated, bool) or not isinstance(updated, (int, float)) or updated <= 0:
        return None, "busy" if busy else "", None
    age = max(0.0, round(time.time() - updated / 1000, 1))
    return age, "busy" if busy else "idle", age if busy else None


# OpenCode's placeholder before the first prompt: its own isDefaultTitle pattern, the same in
# 1.19.5 and 2.4.1 ("New session - <ISO time>", "Child session - ..." for a subagent)
DEFAULT_TITLE = re.compile(r"^(New|Child) session - \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")


def session_title(value) -> str:
    """A session's `title` as OpenCode gives it (its own after the first prompt, or the one the
    person set by renaming it; both are this one field, checked on 2.4.1: GET /api/session and
    /api/session/:id). "" for none and for the placeholder a new session starts with."""
    from kaptyorka.adapters.claude import clean_title

    title = clean_title(value)
    return "" if DEFAULT_TITLE.match(title) else title


def _v2_info(svc: Dict[str, str], sid: str) -> "tuple[tuple, str]":
    """(activity(), title) of a V2 session: GET /api/session/:id has title, time.updated, and
    time.busy and time.idle (ms; a turn runs while busy is later than idle), checked on 2.3.2
    (the title on 2.4.1)."""
    try:
        status, data = _v2_call(svc, "GET", f"/api/session/{urllib.parse.quote(sid)}")
        row = (data.get("data") or {}) if status == 200 and isinstance(data, dict) else {}
        t = row.get("time") or {}
    except (OSError, ValueError, TypeError, AttributeError, http.client.HTTPException):
        return (None, "", None), ""
    busy, idle = t.get("busy"), t.get("idle")
    running = isinstance(busy, (int, float)) and not (isinstance(idle, (int, float)) and idle >= busy)
    return activity(t.get("updated"), running), session_title(row.get("title"))


def _v2_activity(svc: Dict[str, str], sid: str) -> "tuple[Optional[float], str, Optional[float]]":
    return _v2_info(svc, sid)[0]


def open_dir() -> Path:
    """Where kaptyorka's V2 TUI plugin notes the session each window shows: <pid>.json."""
    from kaptyorka import paths

    return paths.home() / "opencode-open"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return False
    return True


def _closed_file() -> Path:
    """{"windows": {pid: session}, "closed": {session: ms}}: what each window last showed, and
    the sessions a window has let go of (closed, or moved to another chat), with when."""
    from kaptyorka import paths

    return paths.home() / "opencode-closed.json"


def _load_closed() -> "tuple[Dict[str, str], Dict[str, float]]":
    try:
        data = json.loads(_closed_file().read_text())
        windows, closed = data["windows"], data["closed"]
    except (OSError, ValueError, KeyError, TypeError):
        return {}, {}
    if not (isinstance(windows, dict) and isinstance(closed, dict)):
        return {}, {}
    return ({str(k): v for k, v in windows.items() if valid_id(v)},
            {k: v for k, v in closed.items() if valid_id(k) and isinstance(v, (int, float))
             and not isinstance(v, bool)})


def _note_closed(shown: Dict[str, str], unread: set) -> None:
    """Record the sessions windows let go of since the last look: a window that closed, or
    moved to another chat. A window whose note could not be read now keeps its last one."""
    before = _load_closed()
    windows, closed = before[0], dict(before[1])
    now = time.time() * 1000
    shown = {**{k: v for k, v in windows.items() if k in unread}, **shown}
    for pid, sid in windows.items():
        if shown.get(pid) != sid:
            closed[sid] = now
    for sid in shown.values():
        closed.pop(sid, None)  # open in a window again
    closed = {k: v for k, v in closed.items() if now - v < OPEN_S * 1000}
    if (shown, closed) != before:
        try:
            write_atomic(_closed_file(), json.dumps({"windows": shown, "closed": closed}))
        except OSError:
            pass


def _closed_since() -> Dict[str, float]:
    """session -> when a window let go of it (ms), from _note_closed."""
    return _load_closed()[1]


def _opened() -> Dict[int, Optional[Dict[str, str]]]:
    """pid -> {"session", "directory"} that running V2 TUI shows, from the TUI plugin's notes
    (None while the window shows no chat). A note whose process is gone (or a zombie), or
    older than the process with its pid (a reused pid), is removed, and the sessions windows
    let go of are recorded (_note_closed), so a closed window's chat does not stay as an app's."""
    out: Dict[int, Optional[Dict[str, str]]] = {}
    unread: set = set()
    try:
        notes = list(open_dir().glob("*.json"))
    except OSError:
        return out
    for f in notes:
        try:
            pid = int(f.stem)
        except ValueError:
            continue
        try:
            if _ended(pid) or f.stat().st_mtime * 1000 < _started_ms(pid) - 1000:
                f.unlink()
                continue
            data = json.loads(f.read_text())
        except (OSError, ValueError, IndexError, StopIteration, subprocess.SubprocessError):
            unread.add(str(pid))
            continue  # half written, or the window just closed
        sid = data.get("session") if isinstance(data, dict) else None
        d = data.get("directory") if isinstance(data, dict) else None
        out[pid] = ({"session": sid, "directory": d} if valid_id(sid) and isinstance(d, str) and d
                    else None)
    _note_closed({str(pid): n["session"] for pid, n in out.items() if n}, unread)
    return out


def _ended(pid: int) -> bool:
    """The process is gone, or only a zombie its parent has not reaped yet: state Z in
    /proc/<pid>/stat on Linux, the first letter of `ps -o stat=` elsewhere (BSD/macOS ps(1):
    "Z  Marks a dead process (a zombie)"). A zombie still answers kill(pid, 0)."""
    if not _alive(pid):
        return True
    try:
        if sys.platform.startswith("linux"):
            return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"
        r = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True,
                           timeout=TIMEOUT_S)
        state = r.stdout.strip()
        return state.startswith("Z") if state else not _alive(pid)  # no row: it went meanwhile
    except (OSError, IndexError, subprocess.SubprocessError):
        return False


def _tuis() -> List[int]:
    """OpenCode's terminal windows: not a `serve` and not a process of an app's chat view."""
    return [p for p in _opencode_pids() if not _is_service(p) and not orca.chat(p)]


def _orca_chats() -> Dict[int, "orca.Chat"]:
    """pid -> the Orca chat each OpenCode process of Orca's chat view serves (orca.py). On
    OpenCode 1 that is `opencode acp`, which listens like a TUI (`--port`, default 0; seen on
    1.19.5). On OpenCode 2 `opencode acp` is only a client: it starts a private
    `opencode serve --stdio --port 0` with a random OPENCODE_PASSWORD (Basic auth, user
    opencode) and the chat's environment, never the background service (sst/opencode v2.4.1
    packages/cli/src/commands/handlers/acp.ts, services/standalone.ts)."""
    out = {}
    for pid in _opencode_pids():
        c = orca.chat(pid)
        if c:
            out[pid] = c
    return out


def _private(pid: int, port: int) -> Optional[Dict[str, str]]:
    """The address and auth of an Orca chat's OpenCode 2 private server, like service(); None
    when it has no password in its environment. The password is used for this call only."""
    got = orca.process(pid)
    password = got[1].get("OPENCODE_PASSWORD") if got else None
    if not password:
        return None
    token = base64.b64encode(f"opencode:{password}".encode()).decode()
    return {"url": f"http://127.0.0.1:{port}", "Authorization": f"Basic {token}"}


def _chat_key(pid: int) -> "tuple[Optional[str], Optional[Dict[str, str]], str]":
    """(key, private server or None, folder) of the session an Orca chat process shows: like a
    window's, the newest top-level session in its folder since the process started."""
    from kaptyorka.identity import proc_cwd

    ports = _listen_ports(pid)
    if not ports:
        return None, None, ""  # OpenCode 2's `opencode acp`: its private server answers
    cwd = proc_cwd(pid)
    if _is_service(pid):
        svc = _private(pid, ports[0])
        return (_v2_newest(svc, pid, cwd) if svc else None), svc, cwd
    row = _newest_row(pid, ports[0], cwd)
    return ("opencode:" + row["id"] if row else None), None, cwd


def _is_service(pid: int) -> bool:
    """True for the V2 background service (`opencode serve ...`), not a TUI."""
    try:
        if sys.platform.startswith("linux"):
            argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
            return b"serve" in argv
        r = subprocess.run(["ps", "-o", "args=", "-p", str(pid)], capture_output=True, text=True,
                           timeout=TIMEOUT_S)
        return "serve" in r.stdout.split()
    except (OSError, subprocess.SubprocessError):
        return False


def _listen_ports(pid: int) -> List[int]:
    """TCP ports the process listens on: /proc on Linux, lsof elsewhere."""
    try:
        if sys.platform.startswith("linux"):
            inodes = set()
            for fd in os.listdir(f"/proc/{pid}/fd"):
                try:
                    link = os.readlink(f"/proc/{pid}/fd/{fd}")
                except OSError:
                    continue
                if link.startswith("socket:["):
                    inodes.add(link[8:-1])
            ports = set()
            for table in ("/proc/net/tcp", "/proc/net/tcp6"):
                with open(table) as f:
                    for line in f.readlines()[1:]:
                        c = line.split()
                        if c[3] == "0A" and c[9] in inodes:  # 0A = LISTEN
                            ports.add(int(c[1].rsplit(":", 1)[1], 16))
            return sorted(ports)
        r = subprocess.run(["lsof", "-a", "-p", str(pid), "-iTCP", "-sTCP:LISTEN", "-P", "-n", "-Fn"],
                           capture_output=True, text=True, timeout=TIMEOUT_S)
        return sorted({int(line.rsplit(":", 1)[1]) for line in r.stdout.splitlines()
                       if line.startswith("n")})
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return []


def _opencode_pids() -> List[int]:
    if sys.platform.startswith("linux"):
        pids = []
        for d in os.listdir("/proc"):
            try:
                if d.isdigit() and Path(f"/proc/{d}/comm").read_text().strip() == "opencode":
                    pids.append(int(d))
            except OSError:
                continue
        return pids
    try:
        r = subprocess.run(["pgrep", "-x", "opencode"], capture_output=True, text=True,
                           timeout=TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return []
    return [int(p) for p in r.stdout.split()]


def deaf_tuis(v2: Optional[bool] = None) -> List[int]:
    """Running OpenCode TUIs the hub cannot reach. V1: no listening port (started without
    --port, e.g. from a terminal opened before kaptyorka joined). V2: every TUI while no
    background service runs (--standalone, or the service is disabled): each then talks to a
    private server of its own, and the bridge reaches V2 only through the service."""
    if service():
        return []
    if major() >= 2 if v2 is None else v2:
        return _tuis()
    return [pid for pid in _tuis() if not _listen_ports(pid)]


def _path_dirs(path: str) -> List[str]:
    return [os.path.realpath(d) for d in path.split(os.pathsep) if d]


def login_path(run: Callable = subprocess.run) -> str:
    """PATH as a login shell of this user sets it (what a new terminal gets), else ours."""
    shell = os.environ.get("SHELL") or "/bin/sh"
    try:
        r = run([shell, "-lc", 'printf %s "$PATH"'], capture_output=True, text=True,
                timeout=TIMEOUT_S, stdin=subprocess.DEVNULL)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip().splitlines()[-1]
    except (OSError, subprocess.SubprocessError):
        pass
    return os.environ.get("PATH", "")


def _ours(path: Path) -> bool:
    try:
        return WRAPPER_MARK in path.read_text(errors="replace")[:400]
    except OSError:
        return False


def find_ports() -> Dict[int, int]:
    """pid -> server port of every running OpenCode TUI that listens (started with --port 0)."""
    out = {}
    for pid in _opencode_pids():
        ports = _listen_ports(pid)
        if ports:
            out[pid] = ports[0]
    return out


def _auth(pid: int) -> Dict[str, str]:
    """Basic auth if the TUI was started with OPENCODE_SERVER_PASSWORD (Linux and macOS: the
    environment of this user's own process, orca.process)."""
    got = orca.process(pid)
    env = got[1] if got else {}
    if not env.get("OPENCODE_SERVER_PASSWORD"):
        return {}
    user = env.get("OPENCODE_SERVER_USERNAME") or "opencode"
    token = base64.b64encode(f"{user}:{env['OPENCODE_SERVER_PASSWORD']}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def _call(pid: int, port: int, method: str, path: str, body: Optional[dict] = None,
          timeout: float = TIMEOUT_S):
    """(status, decoded JSON or None); raises OSError (URLError included) if unreachable."""
    headers = _auth(pid)
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers,
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        e.close()
        return e.code, None


def _started_ms(pid: int) -> int:
    """When the process started, in ms since the epoch (rounded down to the second)."""
    if sys.platform.startswith("linux"):
        ticks = int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])  # field 22
        with open("/proc/stat") as f:
            btime = next(int(line.split()[1]) for line in f if line.startswith("btime "))
        return (btime + ticks // os.sysconf("SC_CLK_TCK")) * 1000
    r = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                       timeout=TIMEOUT_S, env={**os.environ, "LC_ALL": "C"})
    return int(time.mktime(time.strptime(r.stdout.strip(), "%a %b %d %H:%M:%S %Y"))) * 1000


class NeedsPassword(Exception):
    """The TUI's server answered 401 and its password could not be read."""


def _list(pid: int, port: int, timeout: float = TIMEOUT_S) -> list:
    status, data = _call(pid, port, "GET", "/session", timeout=timeout)
    if status == 401:
        raise NeedsPassword(f"opencode server on port {port} needs a password "
                            "(not readable on this OS)")
    return data if status == 200 and isinstance(data, list) else []


def _argv(pid: int) -> List[str]:
    """The process's command line ([] if it cannot be read)."""
    try:
        if sys.platform.startswith("linux"):
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
            return [a.decode(errors="replace") for a in raw.split(b"\0")[:-1]]
        r = subprocess.run(["ps", "-o", "args=", "-p", str(pid)], capture_output=True, text=True,
                           timeout=TIMEOUT_S)
        return r.stdout.split()
    except (OSError, subprocess.SubprocessError):
        return []


def _opened_with(pid: int) -> "tuple[Optional[str], bool]":
    """(the session id a V1 TUI was started on with -s/--session, whether with -c/--continue):
    OpenCode 1.19.5's own flags (`opencode --help`). A resumed chat is not written to until
    the person types, so its time.updated is older than the window."""
    argv, sid, cont = _argv(pid), None, False
    for i, a in enumerate(argv[1:], 1):
        if a in ("-s", "--session") and i + 1 < len(argv):
            sid = argv[i + 1]
        elif a.startswith("--session="):
            sid = a.split("=", 1)[1]
        elif a in ("-c", "--continue"):
            cont = True
    return (sid if valid_id(sid) else None), cont


def _claims(pids) -> Dict[int, str]:
    """pid -> the session each of these V1 TUIs was started on (-s), for the ones that were."""
    return {pid: sid for pid in pids for sid in [_opened_with(pid)[0]] if sid}


def _newest_row(pid: int, port: int, cwd: str, others: frozenset = frozenset()) -> Optional[dict]:
    """The session a V1 TUI shows, as far as its server tells: the most recently updated one in
    cwd since the TUI started, not one another window was started on by id (others); else the
    one it was started on (-s <id>, or -c: the folder's newest). None before its first prompt.

    Sessions from earlier runs in the same folder are stored too; nobody sees those. OpenCode 1
    has no way to say which chat a window shows (no TUI plugin, no route): a window switched to
    an older chat shows it from its first new step.
    """
    sid, cont = _opened_with(pid)
    # the start time is rounded down to the second: a chat made in that second, just before
    # a window opened by id (-s), is not a step in that window
    since = _started_ms(pid) + (1000 if sid else 0)
    rows = [s for s in _list(pid, port) if s.get("directory") == cwd]
    here = [s for s in rows if s.get("time", {}).get("updated", 0) >= since
            and s.get("id") not in others]
    if here:
        return max(here, key=lambda s: s.get("time", {}).get("updated", 0))
    if sid:
        return next((s for s in rows if s.get("id") == sid), None)
    top = [s for s in rows if not s.get("parentID")]
    return max(top, key=lambda s: s.get("time", {}).get("updated", 0)) if cont and top else None


def _newest(pid: int, port: int, cwd: str) -> Optional[str]:
    claims = _claims(find_ports())
    row = _newest_row(pid, port, cwd, frozenset(v for p, v in claims.items() if p != pid))
    return "opencode:" + row["id"] if row else None


def _busy(pid: int, port: int) -> set:
    """V1: the ids GET /session/status names busy or retrying (it lists only those; 1.19.5)."""
    status, data = _call(pid, port, "GET", "/session/status")
    if status != 200 or not isinstance(data, dict):
        return set()
    return {k for k, v in data.items() if isinstance(v, dict) and v.get("type") in ("busy", "retry")}


def session_key(pid: int, cwd: str) -> Optional[str]:
    """identity.RESOLVERS["opencode"]: the key of the TUI's current session, or None for now."""
    ports = _listen_ports(pid)
    if not ports:
        return None
    try:
        return _newest(pid, ports[0], cwd)
    except (OSError, ValueError, TypeError, KeyError, StopIteration, IndexError,
            http.client.HTTPException, subprocess.SubprocessError, NeedsPassword):
        return None


def _v2_logged_in(run: Callable) -> Optional[bool]:
    """OpenCode 2: `opencode auth list --standalone --format json`. Without --standalone every
    auth command connects to, and so starts, the long-lived background service
    (sst/opencode v2.3.2 packages/cli/src/commands/handlers/auth/list.ts:19-34 via
    auth/shared.ts:9-12, ServerConnection.resolve; --standalone: server-connection.ts:51-53).
    The JSON lists integrations with their connections, each {type: "credential", ...} (stored)
    or {type: "env", ...} (a provider variable): packages/schema/src/connection.ts:18-37.
    A stored credential is logged in; anything else (env keys only, none, unreadable) is None,
    never False: env keys and free models are real ways to use OpenCode. 15 s: --standalone
    boots a private server first."""
    out = login_output("opencode", ["auth", "list", "--standalone", "--format", "json"], run,
                       timeout=V2_LOGIN_TIMEOUT_S)
    try:
        rows = json.loads(out or "")
    except ValueError:
        return None
    if not isinstance(rows, list):
        return None
    stored = any(isinstance(c, dict) and c.get("type") == "credential"
                 for r in rows if isinstance(r, dict) and isinstance(r.get("connections"), list)
                 for c in r["connections"])
    return True if stored else None


class OpenCodeAdapter:
    tool = "opencode"
    prefix = "opencode"
    restart_note = ("OpenCode: open a new terminal and restart OpenCode to pick up kaptyorka "
                    "(on OpenCode 2, its background service too)")

    def __init__(self, home: Optional[Path] = None,
                 find_ports: Callable[[], Dict[int, int]] = find_ports,
                 log: Callable[[str], None] = print, run: Callable = subprocess.run):
        self.home = home or Path.home()
        self.find_ports = find_ports
        self.log = log
        self.run = run
        self._locked: set = set()  # ports already logged as needing a password
        self.ended_keys: set = set()  # sessions of the last sessions() that ended (_ended)

    def _skip(self, e: NeedsPassword, port: int) -> None:
        if port not in self._locked:
            self._locked.add(port)
            self.log(str(e))

    def installed(self) -> bool:
        return shutil.which("opencode") is not None

    def logged_in(self, run: Callable) -> Optional[bool]:
        """True when OpenCode has a credential: its auth.json ($XDG_DATA_HOME/opencode, which
        `opencode auth login` writes in 1.x), else what `opencode auth list` counts ("N
        credentials", then "M environment variables" for provider keys in the environment).
        Never False on V1: OpenCode also runs free models and providers set in opencode.json
        with no login, so finding none is "unknown", not "not logged in". V2: the same rule, see
        _v2_logged_in."""
        data = Path(os.environ.get("XDG_DATA_HOME") or self.home / ".local" / "share")
        try:
            auth = json.loads((data / "opencode" / "auth.json").read_text())
            if isinstance(auth, dict) and auth:
                return True
        except (OSError, ValueError):
            pass
        if major() >= 2:
            return _v2_logged_in(run)
        out = re.sub(r"\x1b\[[0-9;]*m", "", login_output("opencode", ["auth", "list"], run) or "")
        counts = [int(n) for n in re.findall(r"(\d+)\s+(?:credentials?|environment variables?)\b", out)]
        return True if any(counts) else None

    def sessions(self) -> List[Session]:
        from kaptyorka.identity import proc_cwd

        svc = service()
        if svc:
            return self._v2_sessions(svc)
        out, shown, unread = [], {}, set()
        ports = self.find_ports()
        claims = _claims(ports)
        chats = _orca_chats()
        for pid, port in ports.items():
            if pid in chats and _is_service(pid):  # OpenCode 2 in Orca's chat view
                s = self._chat_session(pid)
                out += [s] if s else []
                continue
            try:
                cwd = proc_cwd(pid)
                row = _newest_row(pid, port, cwd, frozenset(v for p, v in claims.items() if p != pid))
                busy = _busy(pid, port) if row else set()
            except NeedsPassword as e:
                self._skip(e, port)
                unread.add(str(pid))
                continue
            except (OSError, ValueError, TypeError, KeyError, StopIteration, IndexError,
                    http.client.HTTPException, subprocess.SubprocessError):
                unread.add(str(pid))
                continue  # TUI just exited
            if row and valid_id(row.get("id")):
                shown[str(pid)] = row["id"]
            if row:
                idle_s, act, write_s = activity(row.get("time", {}).get("updated"), row["id"] in busy)
                out.append(Session("opencode:" + row["id"], self.tool,
                                   os.path.basename(cwd.rstrip("/")), act, cwd=cwd,
                                   title=session_title(row.get("title")),
                                   idle_s=idle_s, write_s=write_s,
                                   closable=not _is_service(pid) and pid not in chats))
        # two windows in one folder can map to the same chat (the newest-chat guess): closing
        # it would end both, so end() refuses and no x is offered
        windows: Dict[str, int] = {}
        for s in out:
            windows[s.key] = windows.get(s.key, 0) + s.closable
        out = [replace(s, closable=False) if windows[s.key] > 1 else s for s in out]
        _note_closed(shown, unread)  # a window that closed, or moved on: its chat ended here
        self.ended_keys = self._ended(out)
        return out

    def _ended(self, listed: List[Session]) -> set:
        """The sessions a window let go of (closed, or moved to another chat) and that are not
        listed now: the bridge tells the hub they ended, so they leave at once. OpenCode's list
        is not complete (bridge.COMPLETE), so without this the hub keeps one ONLINE_S."""
        return {f"opencode:{sid}" for sid in _closed_since()} - {s.key for s in listed}

    def _v2_sessions(self, svc: Dict[str, str]) -> List[Session]:
        from kaptyorka.identity import proc_cwd

        out, seen = [], set()
        opened = _opened()  # what each window shows, as its TUI plugin says: exact, idle or not
        tuis = _tuis()
        for pid, note in sorted(opened.items()):
            key = f"opencode:{note['session']}" if note else ""
            if key and key not in seen:
                seen.add(key)
                cwd = note["directory"]
                # its window proven (end()): closable; a guessed or an app's session is not
                out.append(replace(self._v2_session(svc, key, cwd), closable=pid in tuis))
        for pid in _orca_chats():  # an app's chat view: its own private server, not the service
            s = self._chat_session(pid)
            if s and s.key not in seen:
                seen.add(s.key)
                out.append(s)
        for pid in tuis:
            if pid in opened:
                continue
            try:  # no note (a TUI started before the plugin had it): guess from its folder
                cwd = proc_cwd(pid)
                key = _v2_newest(svc, pid, cwd, frozenset(seen))
            except (OSError, ValueError, TypeError, KeyError, StopIteration, IndexError,
                    AttributeError, http.client.HTTPException, subprocess.SubprocessError):
                continue  # TUI just exited, or the service is restarting
            if key and key not in seen:
                seen.add(key)
                out.append(self._v2_session(svc, key, cwd))
        try:  # open in an app with no window here (desktop, web): from the service alone
            unclaimed = _v2_unclaimed(svc, frozenset(seen))
        except (OSError, ValueError, TypeError, AttributeError, http.client.HTTPException):
            unclaimed = []  # the service is restarting: the windows above still count
        for key, cwd, updated, running, title in unclaimed:  # from the list row: no call each
            idle_s, act, write_s = activity(updated, running)
            out.append(Session(key, self.tool, os.path.basename(cwd.rstrip("/")), act, cwd=cwd,
                               title=title, idle_s=idle_s, write_s=write_s))
        self.ended_keys = self._ended(out)
        return out

    def _chat_session(self, pid: int) -> Optional[Session]:
        """The session of an Orca chat's OpenCode 2 private server, not closable from the page
        (no terminal window: the app owns the process)."""
        try:
            key, svc, cwd = _chat_key(pid)
            if not key or not svc:
                return None
            return self._v2_session(svc, key, cwd)
        except (OSError, ValueError, TypeError, KeyError, StopIteration, IndexError,
                AttributeError, http.client.HTTPException, subprocess.SubprocessError):
            return None  # it just exited

    def _chat_of(self, key: str) -> "List[orca.Chat]":
        """Every Orca chat whose process shows this session. Chats in one folder share storage,
        so two can map to the same session (the newest is only a guess): the caller sends only
        when exactly one does, never to a chat that may be another's."""
        found = []
        for pid, c in _orca_chats().items():
            try:
                if _chat_key(pid)[0] == key:
                    found.append(c)
            except (OSError, ValueError, TypeError, KeyError, StopIteration, IndexError,
                    AttributeError, http.client.HTTPException, subprocess.SubprocessError,
                    NeedsPassword):
                continue
        return found

    def _v2_session(self, svc: Dict[str, str], key: str, cwd: str) -> Session:
        (idle_s, act, write_s), title = _v2_info(svc, key.partition(":")[2])
        return Session(key, self.tool, os.path.basename(cwd.rstrip("/")), act, cwd=cwd,
                       title=title, idle_s=idle_s, write_s=write_s)

    def _windows(self, sid: str) -> List[int]:
        """The pids of the terminal windows (TUIs) proven to show this session now. V2: a note
        of kaptyorka's TUI plugin names it (_opened drops a dead or reused pid's note) and its
        pid is an opencode process that is not the service. V1 is a guess, not proof: a TUI's own
        server, not an `opencode serve`, whose newest session in its folder since it started
        (or the one its -s/-c command line opened) is this one; end() refuses when that is more
        than one window."""
        from kaptyorka.identity import proc_cwd

        if service():
            tuis = set(_tuis())
            return sorted(pid for pid, note in _opened().items()
                          if note and note["session"] == sid and pid in tuis)
        out = []
        ports = self.find_ports()
        claims = _claims(ports)
        for pid, port in ports.items():
            try:
                if _is_service(pid) or orca.chat(pid):  # no terminal window
                    continue
                row = _newest_row(pid, port, proc_cwd(pid),
                                  frozenset(v for p, v in claims.items() if p != pid))
            except (OSError, ValueError, TypeError, KeyError, StopIteration, IndexError,
                    http.client.HTTPException, subprocess.SubprocessError, NeedsPassword):
                continue
            if row and row.get("id") == sid:
                out.append(pid)
        return out

    def end(self, key: str) -> None:
        """Close the terminal windows that show this session (the page's close, left.py): SIGTERM
        to each window process proven to show it now (_windows), never the V2 service, then wait
        up to EXIT_WAIT_S for them to exit. The chat stays in OpenCode's own store. Raises
        ValueError when nothing was ended: not open in a window here (an app's session has no
        process on this machine), on OpenCode 1 more than one window maps to it, or a window
        did not exit."""
        sid = key.partition(":")[2]
        if not valid_id(sid):
            raise ValueError(f"not an OpenCode session id: {key}")
        pids = self._windows(sid)
        if not pids:
            raise ValueError("not open in an OpenCode terminal window on this machine")
        if len(pids) > 1 and not service():  # V1 guesses: which window shows it is not known
            raise ValueError("open in more than one OpenCode 1 window here; close it there")
        sent = []
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
                sent.append(pid)
            except ProcessLookupError:
                continue  # it closed meanwhile
        deadline = time.monotonic() + EXIT_WAIT_S
        while any(not _ended(p) for p in sent) and time.monotonic() < deadline:
            time.sleep(0.1)
        if any(not _ended(p) for p in sent):
            raise ValueError("its OpenCode window did not exit")

    def deliver(self, key: str, text: str) -> None:
        sid = key.partition(":")[2]
        if not valid_id(sid):
            raise DeliveryError(f"not an OpenCode session id: {key}")
        chats = self._chat_of(key)
        if chats:  # Orca's chat view shows only what Orca sends it
            if len(chats) == 1 and orca.send(chats[0], text, self.run):
                return
            raise DeliveryError(f"opencode session {key}: {orca.PULL}")
        svc = service()
        if svc:
            try:
                status, _ = _v2_call(svc, "POST", f"/api/session/{urllib.parse.quote(sid)}/prompt",
                                     {"text": text, "delivery": "queue", "resume": True})
            except (OSError, ValueError, http.client.HTTPException) as e:
                raise DeliveryError(f"opencode session {key}: {e}") from e
            if not 200 <= status < 300:
                raise DeliveryError(f"opencode session {key} refused: HTTP {status}")
            return
        deadline = time.monotonic() + TIMEOUT_S
        for pid, port in self.find_ports().items():
            left = deadline - time.monotonic()
            if left <= 0:
                break
            try:
                if not any(s.get("id") == sid for s in _list(pid, port, left)):
                    continue
                status, _ = _call(pid, port, "POST", f"/session/{sid}/prompt_async",
                                  {"parts": [{"type": "text", "text": text}]},
                                  max(deadline - time.monotonic(), 0.1))
            except NeedsPassword as e:
                self._skip(e, port)
                continue
            except (OSError, ValueError, AttributeError, http.client.HTTPException) as e:
                raise DeliveryError(f"opencode session {key}: {e}") from e
            if not 200 <= status < 300:
                raise DeliveryError(f"opencode session {key} refused: HTTP {status}")
            return
        raise DeliveryError(f"opencode session {key}: no running OpenCode server has it")

    def configure(self, kaptyorka: str) -> List[str]:
        lines = []
        conf = self.home / ".config" / "opencode"
        entry = {"type": "local", "command": [kaptyorka, "mcp"], "enabled": True}

        def add_mcp(data: dict) -> bool:
            servers = data.setdefault("mcp", {})
            if servers.get("kaptyorka") == entry:
                return False
            servers["kaptyorka"] = entry
            return True

        result = merge_json(conf / "opencode.json", add_mcp)
        if result == "broken":
            self.log(f"left alone, not valid JSON: {conf / 'opencode.json'}")
        elif result == "changed":
            lines.append(f"OpenCode: kaptyorka MCP server added to {conf / 'opencode.json'}")

        v2 = major() >= 2
        lines += self.install_hub(kaptyorka, v2)

        return lines + self._server_on(v2)

    def install_command(self, kaptyorka: str) -> List[str]:
        """At bridge start: the wrapper for a machine that joined before it existed, or that
        changed OpenCode's version since. Only when OpenCode is joined (its plugin is there)."""
        if not (self.home / ".config" / "opencode" / "plugins" / "kaptyorka.js").exists():
            return []
        return self._server_on(major() >= 2)

    def wrapper(self) -> Path:
        return self.home / ".local" / "bin" / "opencode"

    def _server_on(self, v2: bool) -> List[str]:
        """Make every new V1 TUI listen: the wrapper when ~/.local/bin comes before the real
        opencode on a login shell's PATH, else the alias. V2 has no --port flag: neither."""
        w = self.wrapper()
        if v2:
            return self._drop_wrapper() + remove_alias(self.home, ALIAS, "OpenCode")
        path = login_path(self.run)
        dirs = _path_dirs(path)
        here = os.path.realpath(w.parent)
        if w.exists() and not _ours(w):
            why = f"{w} is OpenCode itself (or not ours)"
        elif here not in dirs:
            why = f"{w.parent} is not on PATH"
        else:
            rest = os.pathsep.join(d for d in path.split(os.pathsep)
                                   if d and os.path.realpath(d) != here)
            real = shutil.which("opencode", path=rest)
            if real is None:
                why = "no opencode found on PATH"
            else:
                real_dir = os.path.realpath(os.path.dirname(real))
                if real_dir in dirs and dirs.index(real_dir) < dirs.index(here):
                    why = f"{os.path.dirname(real)} comes before {w.parent} on PATH"
                else:
                    text = WRAPPER % {"mark": WRAPPER_MARK, "real": shlex.quote(real)}
                    lines = []
                    if not w.exists() or w.read_text(errors="replace") != text:
                        w.parent.mkdir(parents=True, exist_ok=True)
                        write_atomic(w, text)
                        os.chmod(w, 0o755)
                        lines.append(f"OpenCode: wrapper written to {w}: new OpenCode windows"
                                     " start with their local server, so kaptyorka can push")
                    return lines + remove_alias(self.home, ALIAS, "OpenCode")
        lines = self._drop_wrapper()
        line = add_alias(self.home, ALIAS, "OpenCode", self.log)
        if line:
            self.log(f"OpenCode: no wrapper ({why}); using the shell alias instead")
            lines.append(line)
        return lines

    def _drop_wrapper(self) -> List[str]:
        w = self.wrapper()
        if (w.exists() or w.is_symlink()) and _ours(w):
            w.unlink()
            return [f"OpenCode: wrapper removed ({w})"]
        return []

    def install_hub(self, kaptyorka: str, v2: Optional[bool] = None) -> List[str]:
        """The plugin and /hub; also run at bridge start, so an update (or a new OpenCode major)
        brings them. V1: the plugin answers /hub (commands/hub.md) and shows toasts. V2: the TUI
        plugin (plugins/kaptyorka-hub/tui.js) has /hub and the indicator, and our hub.md goes,
        since OpenCode 2 would list it next to the plugin's /hub. Files someone else wrote are
        left alone."""
        conf = self.home / ".config" / "opencode"
        lines = []
        plugin = conf / "plugins" / "kaptyorka.js"
        v2 = major() >= 2 if v2 is None else v2
        text = (PLUGIN_V2 if v2 else PLUGIN) % json.dumps(kaptyorka)
        if not plugin.exists() or plugin.read_text() != text:
            plugin.parent.mkdir(parents=True, exist_ok=True)
            plugin.write_text(text)
            lines.append(f"OpenCode: kaptyorka plugin written to {plugin}")
        if v2:
            return lines + self._write_tui(kaptyorka) + self._drop_command()
        command = conf / "commands" / "hub.md"
        try:
            old = command.read_text() if command.exists() else None
            if old is not None and COMMAND_MARK not in old:
                self.log(f"left alone, not written by kaptyorka: {command}")
            elif old != COMMAND:
                command.parent.mkdir(parents=True, exist_ok=True)
                write_atomic(command, COMMAND)
                lines.append(f"OpenCode: /hub command written to {command}")
        except OSError as e:
            self.log(f"could not write {command}: {e}")
        return lines + self._drop_tui()

    def tui_plugin(self) -> Path:
        return self.home / ".config" / "opencode" / "plugins" / TUI_DIR / "tui.js"

    def _write_tui(self, kaptyorka: str) -> List[str]:
        f = self.tui_plugin()
        text = TUI_V2 % {"mark": TUI_MARK, "exe": json.dumps(kaptyorka),
                         "open": json.dumps(str(open_dir()))}
        try:
            old = f.read_text(errors="replace") if f.exists() else None
            others = f.parent.is_dir() and any(p.name != "tui.js" for p in f.parent.iterdir())
            if (old is not None and TUI_MARK not in old[:400]) or (old is None and others):
                self.log(f"left alone, not written by kaptyorka: {f.parent}")
                return []
            if old == text:
                return []
            f.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(f, text)
        except OSError as e:
            self.log(f"could not write {f}: {e}")
            return []
        return [f"OpenCode: /hub and the hub indicator written to {f}"]

    def _drop_tui(self) -> List[str]:
        f = self.tui_plugin()
        try:
            if TUI_MARK not in f.read_text(errors="replace")[:400]:
                return []
            f.unlink()
        except OSError:
            return []
        try:
            f.parent.rmdir()  # only when nothing else is in it
        except OSError:
            pass
        return [f"OpenCode: /hub plugin removed ({f})"]

    def _drop_command(self) -> List[str]:
        command = self.home / ".config" / "opencode" / "commands" / "hub.md"
        try:
            if COMMAND_MARK in command.read_text():
                command.unlink()
                return [f"OpenCode: /hub command removed ({command})"]
        except OSError:
            pass
        return []

    def unconfigure(self) -> List[str]:
        conf = self.home / ".config" / "opencode"
        lines = self._drop_command() + self._drop_tui()

        def drop_mcp(data: dict) -> bool:
            servers = data.get("mcp")
            if not isinstance(servers, dict) or "kaptyorka" not in servers:
                return False
            del servers["kaptyorka"]
            if not servers:
                del data["mcp"]
            return True

        result = merge_json(conf / "opencode.json", drop_mcp)
        if result == "broken":
            self.log(f"left alone, not valid JSON: {conf / 'opencode.json'}")
        elif result == "changed":
            lines.append(f"OpenCode: kaptyorka MCP server removed from {conf / 'opencode.json'}")
        plugin = conf / "plugins" / "kaptyorka.js"
        if plugin.exists() or plugin.is_symlink():
            plugin.unlink()
            lines.append(f"OpenCode: kaptyorka plugin removed ({plugin})")
        return lines + self._drop_wrapper() + remove_alias(self.home, ALIAS, "OpenCode")
