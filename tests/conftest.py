import collections
import faulthandler
import os
import shlex
import signal
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

import pytest

_REAL_CONNECT = sqlite3.connect

# macOS: the default temp folder (/var/folders/xx/.../T) makes tmp_path so long that a Unix
# socket inside it passes the 104-byte limit ("AF_UNIX path too long"). Set before pytest makes
# its base temp folder, and inherited by the xdist workers.
if os.uname().sysname == "Darwin" and len(tempfile.gettempdir()) > 20:
    os.environ["TMPDIR"] = "/tmp"
    tempfile.tempdir = None


def _connect_without_fsync(*args, **kwargs):
    """Test databases are thrown away: no fsync per write (the store writes in autocommit
    mode, so each write was a disk sync; a hub-backed test spent most of its setup there).
    Only what survives a power cut changes, which no test checks."""
    conn = _REAL_CONNECT(*args, **kwargs)
    conn.execute("PRAGMA synchronous=OFF")
    return conn


def pytest_configure(config):
    sqlite3.connect = _connect_without_fsync
    # the fast suite never sees the real home: ~/.claude, ~/.kaptyorka and ~/.gitconfig of
    # whoever runs it stay untouched, also with several workers (-n auto). Slow tests start
    # real agent tools, which need the real home and its logins.
    if config.getoption("markexpr", "").strip() == "not slow":
        fake = tempfile.mkdtemp(prefix="kaptyorka-test-home-")
        os.environ["HOME"] = fake
        os.environ["KAPTYORKA_HOME"] = os.path.join(fake, ".kaptyorka")
        for k in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
            os.environ.setdefault(k, "test")
        for k in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
            os.environ.setdefault(k, "test@example.invalid")
        config._kaptyorka_fake_home = fake
    if sys.platform == "darwin" and os.environ.get("PYTEST_XDIST_WORKER"):
        _name_the_tests_on_sigint()


# macOS CI: a worker that gets SIGINT says which tests it ran in the last seconds. execnet sends
# its own worker SIGINT about 5 s after the worker's channel to the controller (fd 3 and 4)
# broke, so the culprit is a test just before the one that was running, not that one.
_RECENT = collections.deque(maxlen=200)


def pytest_runtest_logstart(nodeid, location):
    _RECENT.append((time.monotonic(), nodeid))


def _name_the_tests_on_sigint():
    err = os.dup(2)   # the real stderr: pytest captures fd 2 only while a test runs

    def said(signum, frame):
        now = time.monotonic()
        lines = [f"{now - t:6.1f} s ago  {n}" for t, n in _RECENT if now - t < 30]
        os.write(err, (f"\n[{os.environ.get('PYTEST_XDIST_WORKER')}] SIGINT; the tests this worker started"
                       f" in the last 30 s (execnet sends SIGINT ~5 s after a test broke fd 3/4):\n  "
                       + "\n  ".join(lines) + "\n").encode())
        faulthandler.dump_traceback(file=err, all_threads=True)
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, said)


def pytest_unconfigure(config):
    fake = getattr(config, "_kaptyorka_fake_home", None)
    if fake:
        shutil.rmtree(fake, ignore_errors=True)


# Commands that touch the real machine: services, the pipx install, agent tools.
FENCED = {"nvidia-smi", "systemctl", "launchctl", "loginctl", "systemd-run", "pipx",
          "claude", "codex", "opencode", "cursor", "sudo"}
# A real box may be installed on the dev machine: no test may run anything there.
REAL_BOX = ("/usr/local/libexec/kaptyorka", "/etc/kaptyorka", "/private/etc/kaptyorka")


@pytest.fixture(autouse=True)
def opencode_v1(monkeypatch):
    """OpenCode V1 unless a test says otherwise: no `opencode --version`, no V2 service."""
    from kaptyorka.adapters import opencode

    monkeypatch.setattr(opencode, "major", lambda: 1)
    monkeypatch.setattr(opencode, "service", lambda: None)
    # the fake servers run in the test's own process, whose command line is pytest's (-c...)
    monkeypatch.setattr(opencode, "_argv", lambda pid: ["opencode"])
    # no login shell of the real user: PATH as the test has it (tests of the wrapper set one)
    monkeypatch.setattr(opencode, "login_path", lambda run=None: os.environ.get("PATH", ""))


@pytest.fixture(autouse=True)
def fence_real_commands(request, monkeypatch):
    """Fail any test (except `slow` ones) that would run a fenced command for real.

    Guards Popen itself, which run/check_output/call use, so a default argument
    bound to the real `subprocess.run` at import time is still caught.
    """
    if request.node.get_closest_marker("slow"):
        return
    real_init = subprocess.Popen.__init__

    def guarded(self, args, *a, **kw):
        argv = shlex.split(args) if isinstance(args, str) else list(args)
        name = os.path.basename(os.fsdecode(argv[0])) if argv else ""
        if name in FENCED:
            pytest.fail(f"test tried to run the real `{name}` ({argv!r}); inject a fake `run`",
                        pytrace=False)
        if any(r in os.fsdecode(x) for x in argv for r in REAL_BOX):
            pytest.fail(f"test tried to touch the real installed box ({argv!r}); use a temp path",
                        pytrace=False)
        real_init(self, args, *a, **kw)

    monkeypatch.setattr(subprocess.Popen, "__init__", guarded)


@pytest.fixture(autouse=True)
def slow_tests_message_only_their_own_sessions(request, monkeypatch):
    """A `slow` test's real bridge sees the developer's own Claude Code sessions too, and its
    hub sends notices by itself (a stuck session's wake-up): deliver only to sessions in a
    test's scratch folder (.kaptyorka-* beside the repository, or the temp folder)."""
    if not request.node.get_closest_marker("slow"):
        return
    import tempfile

    from kaptyorka.adapters.base import DeliveryError
    from kaptyorka.adapters.claude import ClaudeAdapter
    real = ClaudeAdapter.deliver
    temp = os.path.realpath(tempfile.gettempdir())

    def guarded(self, key, text):
        cwd = next((s.cwd for s in ClaudeAdapter.sessions(self) if s.key == key), "")
        if "/.kaptyorka-" not in cwd and not os.path.realpath(cwd or "/").startswith(temp + "/"):
            raise DeliveryError(f"a slow test may not message a session outside its scratch"
                                f" folder: {key} in {cwd or 'an unknown folder'}")
        real(self, key, text)
    monkeypatch.setattr(ClaudeAdapter, "deliver", guarded)


class _Every:
    """Holds every project name; lists none."""

    def __contains__(self, name):
        return True

    def __iter__(self):
        return iter(())


@pytest.fixture(autouse=True)
def every_folder_is_a_team_project(request, monkeypatch):
    """Tests written before the team-project gate use any folder name. They keep working as if
    each were a registered team project; tests marked `team_only` get the real gate."""
    if request.node.get_closest_marker("team_only"):
        return
    from kaptyorka import offhub
    from kaptyorka.bridge import Bridge
    from kaptyorka.store import Store

    monkeypatch.setattr(Store, "team_project", lambda self, project: True)
    real = Bridge._team
    monkeypatch.setattr(Bridge, "_team", lambda self: (_Every(), real(self)[1]))
    monkeypatch.setattr(offhub, "personal", lambda *a, **k: False)
    monkeypatch.setattr(offhub, "save_team", lambda *a, **k: None)  # a shim runs as its own process


@pytest.fixture(autouse=True)
def doors_by_default(monkeypatch):
    """Tests written before the open team keep the door rules: a hub with no open_team row is
    closed here. Open-team tests switch it on (tests/test_open_team.py)."""
    from kaptyorka import store

    monkeypatch.setattr(store, "OPEN_TEAM_DEFAULT", False)


@pytest.fixture(autouse=True)
def no_real_gpu(monkeypatch):
    """The bridge's use reading never finds the real nvidia-smi; tests give a fake one."""
    from kaptyorka import usage

    monkeypatch.setattr(usage, "_nvidia_smi", lambda: None)


FENCE = "f0f0f0f0f0f0f0f0"  # every data fence's boundary in tests, so texts can be compared whole


@pytest.fixture(autouse=True)
def fixed_fence(monkeypatch):
    """A message's data fence has a random boundary per delivery; tests that compare a whole
    text get FENCE instead (tests/test_fence.py checks the random one)."""
    from kaptyorka.secure import kap_fence

    monkeypatch.setattr(kap_fence, "new_boundary", lambda: FENCE)


@pytest.fixture(autouse=True)
def fake_openssl_for_new_hubs(request, monkeypatch):
    """`kaptyorka start --new-hub` makes the hub's certificate: with a fake openssl (fast, and
    the same with or without openssl installed). tests/test_tls.py uses the real one."""
    if request.module.__name__.rpartition(".")[2] == "test_tls":
        return
    import functools

    from helpers import fake_openssl
    from kaptyorka import tls

    monkeypatch.setattr(tls, "have_openssl", lambda: True)
    monkeypatch.setattr(tls, "make_certificate", functools.partial(tls.make_certificate, run=fake_openssl))


@pytest.fixture(autouse=True)
def hub_home(tmp_path, monkeypatch):
    """A hub's tick writes the manager's files under KAPTYORKA_HOME: never the real one."""
    monkeypatch.setenv("KAPTYORKA_HOME", str(tmp_path / "kaptyorka-home"))


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("KAPTYORKA_HOME", str(h / ".kaptyorka"))
    return h


def start_hub(store, port: int = 0, **app_kw):
    """Run a hub on 127.0.0.1 in a thread; return a stop() that is safe to call twice."""
    import uvicorn

    from kaptyorka.hub import build_app

    app = build_app(store, **app_kw)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                           log_level="warning", timeout_graceful_shutdown=1))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert thread.is_alive(), "hub server failed to start"
        assert time.monotonic() < deadline, "hub server did not start within 10 s"
        time.sleep(0.01)

    def stop():
        server.should_exit = True
        thread.join()

    stop.port = server.servers[0].sockets[0].getsockname()[1]
    stop.app = app
    return stop


@pytest.fixture
def hub(tmp_path):
    from kaptyorka.store import Store

    from kaptyorka.manager import ManagerStore

    store = Store(tmp_path / "hub.db", legacy_token="T")
    ManagerStore(store).set_enabled(False, "test")  # no manager files racing the test's home
    stop = start_hub(store)
    yield SimpleNamespace(url=f"http://127.0.0.1:{stop.port}", token="T", store=store)
    stop()
    store.close()
