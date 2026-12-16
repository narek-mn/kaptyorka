"""A real OpenCode chat started the way Orca's chat view starts it, against a hub and a bridge
from this checkout: it must stay on the hub while it sits idle (past the hub's gone window) and
a hub message must reach it through Orca's `orca agent send` at once.

Orca 1.4.309 runs `opencode acp` for a chat (adapters/orca.py), with ORCA_STRUCTURED_SESSION,
ORCA_AGENT_SESSION_ID and ORCA_CLI_COMMAND in its environment, and talks ACP over its stdin and
stdout. Here the chat is made with ACP's own `session/new`, as Orca does; `orca` is a fake
script that records what it was handed and answers "accepted". On OpenCode 1 `opencode acp`
listens itself; on OpenCode 2 it starts a private `opencode serve --stdio --port 0` with a
password: the same test covers both. The sandbox is test_opencode_tui_slow.World's (HOME, XDG_*,
KAPTYORKA_HOME in a temp folder, `kaptyorka join --only opencode`, a hub on a free port,
`kaptyorka bridge`). No model and no login.

Run with: pytest -m slow tests/test_orca_chat_slow.py (needs `opencode` and `tmux` on PATH; one
at a time, never beside the soak; about 3 minutes)."""
import json
import os
import subprocess
import time

import pytest

from test_opencode_tui_slow import SOON_S, World, pytestmark, wait  # noqa: F401  (marks: slow, Linux, tools)

CHAT = "06cc6411-15af-4611-8d63-42ab2b158a9c"
IDLE_S = 100  # longer than the hub's gone window (90 s) and many bridge beats


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    w = World(tmp_path_factory.mktemp("oc-orca"))
    # join asks a login shell for PATH; a machine with a box installed puts its tool shims first
    # there (/etc/profile.d). This test starts `opencode acp` itself and needs no wrapper: the
    # sandbox's PATH as it is, never the box's
    sh = w.root / "bin" / "plain-sh"
    sh.write_text('#!/bin/sh\nexec /bin/sh -c "$2"\n')
    sh.chmod(0o755)
    w.env["SHELL"] = str(sh)
    try:
        w.start()
        yield w
    finally:
        w.stop()
    assert not w.leftovers(), "processes of the sandbox left running"


def test_an_orca_chat_stays_on_the_hub_and_gets_messages_at_once(world):
    got = world.root / "orca-args"
    orca = world.root / "orca-bin" / "orca"
    orca.parent.mkdir()
    orca.write_text(f"#!/bin/sh\nprintf '%s\\0' \"$@\" > {got}\n"
                    "echo '{\"ok\": true, \"result\": {\"status\": \"accepted\"}}'\n")
    orca.chmod(0o755)
    env = {**world.env, "ORCA_STRUCTURED_SESSION": "1", "ORCA_AGENT_SESSION_ID": CHAT,
           "ORCA_CLI_COMMAND": str(orca), "OPENCODE_CLIENT": "acp",
           "OPENCODE_ENABLE_QUESTION_TOOL": "false"}
    folder = str(world.folders["proj-a"])
    acp = subprocess.Popen(["opencode", "acp"], cwd=folder, env=env, stdin=subprocess.PIPE,
                           stdout=subprocess.PIPE, stderr=open(world.root / "acp.log", "w"),
                           start_new_session=True)
    world.procs.append(acp)

    def rpc(i, method, params):
        acp.stdin.write((json.dumps({"jsonrpc": "2.0", "id": i, "method": method,
                                     "params": params}) + "\n").encode())
        acp.stdin.flush()
        while True:
            line = acp.stdout.readline()
            assert line, "opencode acp closed its output:\n" + world.log("acp")
            m = json.loads(line)
            if m.get("id") == i:
                assert "result" in m, m
                return m["result"]

    rpc(1, "initialize", {"protocolVersion": 1, "clientCapabilities": {}})
    sid = rpc(2, "session/new", {"cwd": folder, "mcpServers": []})["sessionId"]
    row = world.shows(sid)
    assert "close" not in row, row  # an app's chat: no x on the page

    deadline = time.monotonic() + IDLE_S
    while time.monotonic() < deadline:  # idle: still there on every look, not only at the end
        assert world.row(sid), f"{sid} dropped off the hub while idle\n" + world.why()
        time.sleep(5)

    text = f"hello from the hub {os.getpid()}-{int(time.time())}"
    status, sent = world.api("POST", "/api/send", {"to": world.row(sid)["name"], "text": text})
    assert status == 200 and sent["sent"], sent
    args = wait("orca agent send ran", SOON_S, lambda: got.exists() and got.read_bytes().split(b"\0")[:-1],
                lambda: world.why())
    assert args[:3] == [b"agent", b"send", f"--id={CHAT}".encode()] and args[-1] == b"--json"
    assert text.encode() in args[3]  # the hub's wrapped message, with its text
    assert world.row(sid), "the chat left the hub after the message"
