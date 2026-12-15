# The box as an SSH host (`box`) for GUI apps (design spec, 2026-12-14)

Status: Linux part built (`kap_sshhost.py`, `kap_sshgate.py`, `kap_sshconf.py`, the box helper's
claude door; container test `tests/secure/slice-ssh.sh`). macOS built (`kap_mac_ssh.py`, section 12;
rows in `tests/mac-box/run.sh`) but OFF: Apple's sshd cannot run inside the box's sandbox profile, so the Mac SSH host is not shipped yet.
This version takes in the security review's binding changes (no root door, a cheap pre-login step,
openssh-server kept off port 22, app terminals, a per-app gate, server-side forwarding rules, the
person's side, the hub path). Goal: GUI apps open a team folder through an SSH host `box`, so their
agents run in the box and are on the hub. Allowed apps: **Orca** and the **Codex app**. Refused:
Claude desktop, VS Code, Cursor. Linux first (Ubuntu 24.04, OpenSSH 9.6, systemd 255). Names:
`alice`, box user `kap-alice`, `bob`, `proj-a`. "v2 4.4" = `~/field-sync/secure-design/07-design-v2.md`.

The v2 rule holds: assume every process in the box is hostile. The SSH door must give the box
nothing it cannot reach today, and let nobody but the person in. No new root process parses
anything that comes from the box or the connection.

## 1. Where the SSH server runs

**A private, unprivileged OpenSSH `sshd -i` per connection, as the box user, inside the box's walls,
started by systemd. The listening socket is on the host's `127.0.0.1` and `::1` only.**

- `kapbox-<box>-ssh.socket`: `ListenStream=127.0.0.1:<port>` and `[::1]:<port>` (the second only
  when the computer has `::1`), `Accept=yes`, `MaxConnections=16`, `TriggerLimitIntervalSec=0` (systemd's trigger limit, 200 in 2 s,
  fails the socket until a restart: any local user could shut the owner out for good), no `NetworkNamespacePath=`: it
  listens in the host's namespace, which the box (own namespace, only `lo`) cannot reach. Port picked
  once from 22100-22999, kept in `/etc/kaptyorka/boxes/<box>/ssh.port`; systemd holds it.
- `kapbox-<box>-ssh@.service`: the same `kc.box_props()` list as chats and the helper (a `%` is
  refused in a unit value except in `MemoryMax=`/`MemoryHigh=`/`CPUQuota=`, which systemd does not
  expand: `75%%` there is invalid, measured), plus `SuccessExitStatus=255` (sshd -i's normal end), `StandardInput=socket`, `StandardOutput=socket`,
  `StandardError=journal`, `Requires=`/`After=` the box's base, forwarder and relay door units,
  `CollectMode=inactive-or-failed`. `ExecStart=/usr/sbin/sshd -i -e -f
  /etc/kaptyorka/boxes/<box>/sshd_config`. Every session and all it starts gets the user, mount view,
  network namespace, slice, system-call filter and `RuntimeMaxSec` of a chat. `-L` targets resolve
  in the box's namespace. sshd as non-root needs no `/run/sshd` (measured in the container test).
  The units are written again at every install and repair, so they carry each release's walls.
- **`kapbox-<box>-sshpre@<connection>.service`**, a root oneshot running `ssh-pre <box>` outside
  the walls, that the connection unit `Requires=` and starts `After=`: if it fails, sshd never
  starts and the connection closes. Not `ExecStartPre=+`: `+` lifts the user and the privileges
  but still runs in the unit's empty root (`TemporaryFileSystem=/`), with no `/dev/null` and no
  python (measured). Its standard input is `/dev/null`; it never sees the connection and reads
  nothing from the box. It is cheap on purpose, since any local user can connect to 127.0.0.1:
  1. **rate limit**: at most 60 connections a minute per box (state in `/run/kaptyorka/ssh/<box>.state`,
     under a lock); more are refused. Known limit: the count is per box, not per caller, so
     another local user can use it up and lock the owner out for that minute (no worse than any
     local user filling the port; a per-uid count needs `skuid`, later hardening);
  2. **quick look**: the box's namespace and forwarder door exist and the helper unit is active
     (one `systemctl is-active`); if not, `ensure_box_running` and `start_helper`;
  3. **full self-check** (`outside_check` plus one wallcheck in a unit with the box's walls) **at most
     every 10 minutes per box**, never per connection; a failed one refuses connections until it passes.
  A refusal closes the connection before sshd starts; the reason goes to
  `/run/kaptyorka/ssh/<box>.last`, which `kaptyorka list` shows. No per-folder repair runs here
  (enter's `repair` covers the person's view of one folder; kaptyorka-guard keeps doing it).
- Host key `/etc/kaptyorka/boxes/<box>/ssh_host_ed25519_key`, `root:kap-<box>` `0640` (the
  self-check wants every file there root-owned; sshd only objects to an open key its own user owns),
  read-only in the box. The box can read it; harmless, as the box is the server and systemd holds
  the port.

Why this one: sshd's pre-login parsing, forwarding and SFTP all run as the box inside the walls, so
an sshd bug gives the attacker the box, which the threat model already grants; `-L` can only reach
the box's `lo`, SFTP only the box's files. The box cannot change the running sshd (`@debug` denied,
Yama `ptrace_scope=1`), its binary or its config (read-only).

Rejected: a root sshd with `ForceCommand` into `enter` (SFTP and forwarding would run in the host's
namespace and view; pre-login parsing as root); one shared sshd (must be root); Dropbear (no
`PermitListen`, no SFTP); a Unix socket with `ProxyCommand` (not every app honours it; later
hardening, like an nftables `skuid` rule).

## 2. Who may log in

- Only the key made for this: `~/.ssh/kaptyorka_box` (ed25519, no passphrase, so apps reconnect
  without a prompt), made **by the person's own process** (`kaptyorka ssh` runs `ssh-keygen` as
  alice). Root never writes in the person's home.
- Its public line goes to root on standard input (`sudo -n hubchat-root ssh-key`), which accepts
  exactly one `ssh-ed25519` line (checked down to its 51 bytes), refuses the box's own git key, and
  writes `/etc/kaptyorka/boxes/<box>/authorized_keys` (root, `0644`):
  `restrict,port-forwarding,permitopen="127.0.0.1:*",permitopen="[::1]:*",from="127.0.0.1,::1" ssh-ed25519 AAAA... kaptyorka box alice`
  (`restrict`: no pty, agent, X11 or user rc). The file is outside the box home, so a box process
  cannot add its own key.
- No passwords, no PAM. Only from loopback (socket and `from=`). bob reaches the port but has no key.

**The `Host box` entry.** Apps list hosts from `~/.ssh/config`, and the first value wins, so
`kaptyorka ssh`, **running as alice**, puts this marked block at the very top (`0600` if new, the
old mode kept otherwise, backup `config.kaptyorka-bak` once, only its own block replaced on rerun;
a `~/.ssh/config` or `~/.ssh` that is a symlink is never written: the block is printed instead):

```
# kaptyorka box begin (written by `kaptyorka ssh`; `kaptyorka ssh --remove` takes it out)
Host box
  HostName 127.0.0.1
  Port 22417
  User kap-alice
  IdentityFile ~/.ssh/kaptyorka_box
  IdentitiesOnly yes
  IdentityAgent none
  HostKeyAlias kaptyorka-box-alice
  UserKnownHostsFile /etc/kaptyorka/boxes/alice/ssh_known_hosts
  StrictHostKeyChecking yes
  ForwardAgent no
  ForwardX11 no
  ForwardX11Trusted no
  PermitRemoteOpen none
  PermitLocalCommand no
Host *
# kaptyorka box end
```

`IdentitiesOnly` + `IdentityAgent none`: alice's other keys are never offered. `Host *` at the end
puts lines that were at the top of her file back in global scope (a plain `Host *` is read by every
app's parser, `Match all` is not). ssh_config has no "RemoteForward none": `PermitRemoteOpen none`
is the client-side half, the server refuses `-R` (3). No `ClearAllForwardings`: Orca uses `-L`. Root
writes the known-hosts file, so there is no first-use question. Only the person's main box gets a
host; separate boxes do not (yet).

## 3. SSH features: the sshd_config

`/etc/kaptyorka/boxes/<box>/sshd_config` (root, `0644`, read-only in the box), as built
(`kap_sshhost.sshd_config`): `AllowUsers kap-alice`, `AuthenticationMethods publickey`, no password,
keyboard-interactive, host-based or GSSAPI login, `UsePAM no`, `StrictModes yes`, `MaxAuthTries 3`,
`LoginGraceTime 20`, `MaxSessions 10`, keep-alive 30 s x 4, and:

```
AllowTcpForwarding local
PermitOpen 127.0.0.1:* [::1]:*
AllowStreamLocalForwarding no
PermitListen none
GatewayPorts no
AllowAgentForwarding no
X11Forwarding no
PermitTunnel no
PermitUserRC no
PermitUserEnvironment no
AcceptEnv LANG LC_ALL
PermitTTY no
Subsystem sftp internal-sftp
ForceCommand /usr/local/libexec/kaptyorka/ssh-gate
```

Local forwarding only to the box's own loopback (`localhost` is not listed: an app that names it is
refused; Orca and the Codex app are to be checked with 127.0.0.1). No stream-local forwarding: it
was only for Claude desktop, which is refused (5). `-R`, `-D` to outside, agent, X11 and tun are
refused by the server, so an app that asks gets a refusal, not a tunnel into alice's account.
`ForceCommand`: every session, SFTP too, runs through the gate (5).

## 4. Hub: identity, hooks, delivery, projects

Sessions over SSH do not pass through `enter`. The gate puts root-owned tool shims first on the
session's `PATH` (`/usr/local/libexec/kaptyorka/box-bin`, read-only in the box):

- **`claude`** (typed in a shell, or started by Orca in its terminal): **no root door.** The shim is
  `helper.py claude ARGS`: it hands the box helper's door (`/run/kapbox/claude.sock`, a socket file
  in the box's own runtime folder, `0600`, the box user's) its arguments, an `O_PATH` descriptor of
  its folder and its three stdio descriptors (SCM_RIGHTS). The helper, which already holds the
  box's Claude token (systemd's `OpenFile=`, `take_token`), checks them as enter does: the folder
  must be a team folder (`team_place`), the flags must pass `kc.filter_args("claude", ...)`, and the
  claude program must be execute-only (`token_readable_problem`). Then it starts `box-exec claude
  ARGS` in a session of its own with the client's stdio, in the client's folder (by its path, which
  must name the same directory as the descriptor: the helper's unit has its own mount namespace, so
  a `fchdir` to the client's descriptor leaves claude in a folder it cannot name; measured), and the token on
  descriptor 3 as one end of a socket pair (`LISTEN_FDS`, the way systemd hands box-exec its
  `OpenFile=`; a socket cannot be reopened through `/proc/<pid>/fd`). box-exec does the rest as for
  an enter chat: the box's settings and MCP, `KAP_CHAT_PID`, the token on a descriptor, never in an
  environment. The shim passes on SIGINT, SIGTERM, SIGHUP, SIGQUIT and SIGWINCH and exits with
  claude's code; when the client goes away (the connection ended) its claude is ended. A box
  process may also use the door: it gets nothing it could not get already (the allow list holds,
  the token stays in claude). A box process could squat the socket file while the helper is down;
  it then gets only the box's own session, as it could anyway.
  The helper does not end while an SSH connection (a box-user `sshd`) or a door claude lives, and
  `ssh-pre` starts it at each connection when it is down.
- **`codex`, `opencode`, `cursor-agent`, `kimi`**: shims that run `box-exec <tool>` directly. No
  door: they hold no token. The flag allow list is not applied in the box (a box process can run
  `/opt/kap-tools/bin/<tool>` itself; the rules are in each tool's managed, read-only files).
- **Codex app**: starts `codex app-server` over SSH; the shim runs it through box-exec, so it gets
  `CODEX_HOME=<box home>/state/codex`: **the box's own Codex sign-in**. The laptop's Codex login is
  never forwarded: the gate drops every variable but a short list, `AcceptEnv` takes only `LANG` and
  `LC_ALL`. Codex's managed `requirements.toml` and hooks apply. Delivery is pull (hooks at turn
  start): the helper cannot reach an app-server it did not start.
- **Identity, projects**: unchanged. The helper learns chats from hooks (session id, folder,
  mailbox socket) and `chat_pid`'s ancestor fallback; `team_place(cwd)` maps
  `/srv/team/alice/proj-a/...` to the project, so the app must open that path (the box home is no
  project). Push where today's works (Claude mailbox, OpenCode, door-started Codex); pull elsewhere.

## 5. The per-app gate (in the box)

`ssh-gate` (`kap_sshgate.py`, root-owned, read-only in the box) is sshd's `ForceCommand`: it runs as
the box user inside the walls before anything the client asked for. It looks at
`SSH_ORIGINAL_COMMAND`:

| App | What it sends | Gate |
| --- | --- | --- |
| Plain shell, a command | anything else | allowed (`bash -c`; no pty) |
| SFTP | `internal-sftp` | allowed (`/usr/lib/openssh/sftp-server`) |
| Orca | its server under `~/.orca-remote` | allowed; `~/.orca-remote` is a writable folder in the box home |
| Codex app | `codex app-server` | allowed; the box's own codex and sign-in (4) |
| Claude desktop | `~/.claude/remote/...` | refused: "Claude desktop over SSH is not allowed in the box yet (it would pass your Claude sign-in into the box)" |
| VS Code, Cursor | `~/.vscode-server`, `~/.cursor-server` (and `-insiders`, VSCodium, `.vscode-remote`) | refused: "VS Code and Cursor can run code on your laptop from a hacked remote; not allowed for the box" |

The gate also sets the session's environment from scratch: `PATH` (box-bin first), `LANG`, the
proxy (`NO_PROXY` for the box's own loopback), `TERM` if well-formed, and `HOME`, `USER`, `LOGNAME`,
`SHELL`, `SSH_CONNECTION`, `SSH_CLIENT`; nothing else from the client.

Stated limits: the gate sees only the command. An app that sends its install script on standard
input to a plain `bash` (VS Code Remote-SSH does) is not recognised there; it then finds no
writable `~/.vscode-server`, `~/.cursor-server` or `~/.claude` (the box home is read-only but for
its state folders and `~/.orca-remote`), so its default install fails, but one set to install
elsewhere (`/tmp`) is not stopped. The gate protects the laptop from a hostile box only as far as
the app's own server never starts.

## 6. Team folders only

The box view is unchanged (`kc.box_props()`): no `/home`, `/run/user`, D-Bus, host `lo` or cgroup
tree. The box home stays read-only except its state folders, plus one new writable folder for an app
server: `.orca-remote` (`kc.APP_DIRS`, made by `kaptyorka ssh` and the installer; optional in the walls,
`ReadWritePaths=-...`, so a box without it still starts). Code there runs only in the box, so it is no
new reach.

## 7. Downloads

No new allow-list hosts. Codex: `codex` is already in the box. Orca: UNVERIFIED whether it uploads
its server from the laptop (test O-1 on a real laptop); if it downloads, that fails (the box reaches
only its allow list) until a measured host list is agreed.

## 8. Terminal filter and flag allow list over SSH

- **Flags.** `claude` keeps enter's allow list (the helper's door applies it, because the token is at
  stake). The other tools, and anything an app starts itself, pick their own flags; their rules are
  in each tool's managed read-only files.
- **tty-filter does not apply.** `PermitTTY no` and `restrict` stop `ssh -t box` and a pty from sshd.
  But apps start their own pty inside the box (Orca's terminals: its server makes the pty and runs a
  shell): the box's output reaches the app's terminal widget unfiltered (OSC 52 clipboard writes,
  report-back answers, open-URL requests). A filter cannot sit in the encrypted stream, and one inside
  the box is the box's. So the person's own app settings are the wall: `kaptyorka ssh` tells them to
  turn off, for host `box` in Orca, **terminal OSC 52 clipboard** (`terminalAllowOsc52Clipboard`) and
  **"Allow this host to control Orca browser tabs"** (`allowRemoteCliControl`). Stated limit: a GUI
  app trusts its remote server more than a terminal trusts output, so a hostile box can show the
  person false text or links; it cannot read or write anything of hers.

## 9. Commands

- `kaptyorka ssh` (runs as the person; `files/kaptyorka` -> `kap_sshconf.py`): makes the key if
  missing, `sudo -n hubchat-root ssh-key` with the public line on stdin (root: openssh-server if
  missing, see 10; host key, known-hosts file, authorized_keys, sshd_config, units, socket on; it
  answers one machine line `KAPTYORKA-SSH port=... user=... alias=... known=...`), writes the block,
  prints at most five lines: add host `box` in Orca and the Codex app and open
  `/srv/team/<you>/<folder>`; the two Orca settings to turn off; what is not allowed; how to undo.
  Safe to rerun (same port, one block).
- **Automatic** (built after 0.13.0): the installer (at the end of `install`) and `kaptyorka join`
  (after `installer rejoin`) run `kap_sshconf.py --auto` **as the person**: the installer starts it
  with her uid, groups and `HOME` and a clean environment, join from her own shell, so root still
  never writes in her home. It does what `kaptyorka ssh` does through `sudo -n hubchat-root ssh-key
  --auto` and says one line, `Apps (Orca, Codex): add SSH host  box`, only when it wrote the block;
  a rerun (same port, one block) says nothing. Any failure (apt offline, sudo refused, a symlinked
  `~/.ssh/config`, found before root turns anything on, no `ssh-keygen`) is one warning line
  `warning: the SSH host box was not set up (...); later:  kaptyorka ssh`, and the install or join
  exits 0. Repair and the auto-update do not add the host; they only rewrite its units when it is on.
- `kaptyorka ssh --remove`: `hubchat-root ssh-off` (socket off, connections ended, units and the
  box's SSH files gone, then root's mark `/etc/kaptyorka/boxes/<box>/ssh.off`), then the block out of
  `~/.ssh/config`. The key file and the package stay. While the mark is there, `ssh-key --auto`
  answers `KAPTYORKA-SSH off` and changes nothing, so the install, join, repair and updates leave
  the host off; `kaptyorka ssh` by hand takes the mark away. `leave` removes the box's folder, mark too.
  `kaptyorka leave` takes the units and files away too.
- `kaptyorka list`: one line `SSH host box: on (127.0.0.1:22417)` or `SSH host box: off (kaptyorka ssh
  turns it on)`, with the last refusal when there was one.
- macOS: **not yet.** `kaptyorka ssh` prints `kaptyorka ssh: not on macOS yet` and exits 2; the
  installer and `kaptyorka join` do not set the host up; `kaptyorka list` says `SSH host box: not on
  macOS yet`. Why: section 12.
- Not built: updates do not wait for SSH connections (an app keeps one open all day, which would
  hold every update back); a session ends at the box's `RuntimeMaxSec` like a chat.

## 10. openssh-server

The box needs `/usr/sbin/sshd` and `/usr/lib/openssh/sftp-server`. When they are missing,
`hubchat-root ssh-key` installs `openssh-server` with apt, with **every service start refused**
(`/usr/sbin/policy-rc.d` exiting 101 for the install; if a policy-rc.d is already there it refuses
and asks the person to install it), then stops and **masks `ssh.socket` and `ssh.service`** and
writes `/etc/kaptyorka/ssh-server-by-kaptyorka`. Masking happens only when that mark is there:
a person's own SSH server is never touched. Afterwards it compares the listeners on port 22 with
those before; anything new is stopped and the command fails. Measured in the container test:
nothing listens on `:22` after the install, after every connection, and after `--remove`.

## 11. Tests

Fast (`tests/test_secure_ssh.py`): the sshd_config, socket and service texts, the key-line parser
and the authorized_keys line, the rate limit and check interval, the gate's verdicts and
environment, the person's config writer (new file, idempotent, keeps the rest and a backup, rerun
replaces only its block, symlinked `~/.ssh/config` or `~/.ssh` refused, remove), and the helper's
claude door end to end with a stand-in for box-exec (token on fd 3, arguments, folder, exit code,
a refused flag never starts it).

Container (`tests/secure/slice-ssh.sh`, rows in `slice-ssh-results.tsv`, run by
`pytest -m slow tests/test_secure_container_slow.py -k ssh`): the real installer, `kaptyorka ssh` as
alice with a real ssh/sftp client: exec and SFTP; connect time warm and cold; `-L` to the box's
loopback works; `-L` to a far host, a LAN host and alice's own loopback server, and `-D` out: no
answer; `-R` refused; `-A` gives no agent; other keys refused; no pty; reads outside the team
folders denied; egress to a non-listed host denied (proxy and direct); the session environment;
the gate's refusals and Orca's and Codex's paths; claude through the door with its token, settings,
allow list, team-folder check, the token unreadable by other box processes, the door's mode, claude
ended with its connection; the rate limit and `list`'s reason; a symlinked config refused;
`--remove`; port 22 empty throughout.

Manual, on a real laptop (each app once): Orca (O-1: does it upload its server; which `-L` host it
uses; its terminal with claude; the two settings), the Codex app (app-server over SSH with the box's
own sign-in; no laptop login reaches the box), and that Claude desktop, VS Code and Cursor get their
line. Plus: `~/.ssh/config` with a `Host *` that sets `User`/`ForwardAgent yes` still lands as
kap-alice with no agent.

## 12. macOS (built, but OFF: not shipped)

**Decision: the Mac SSH host is off in the next release.** Real Mac CI showed that Apple's `sshd`
(OpenSSH 9.8+) sandboxes its own pre-auth child with `sandbox_init`, and macOS refuses a sandbox
inside another (`sandbox-exec` inside the box's profile fails, even when both allow everything), so
`sshd -i` cannot run inside the box's profile. The installer, `kaptyorka join`, `kaptyorka ssh` and
`kaptyorka list` therefore leave the host off (section 9). The code below stays, for the next design:
run `sshd` outside the box profile (as the box user, no write access to anything of the person's)
and sandbox each session itself (the ForceCommand/shell under the box profile). `tests/mac-box/run.sh`
keeps its SSH rows: it makes root's file `/private/etc/kaptyorka/mac-ssh-test`, which lets the
person's half and the root half run on the CI Mac only, and records SSH-DIAG-* measurements.

What follows describes the built (disabled) version.

`kap_mac_ssh.py` (root's half); the person's half (`kap_sshconf.py`), the gate and the box-side
claude door are the Linux ones.

- **Listening.** A LaunchDaemon `com.kaptyorka.ssh.<box>` with `inetdCompatibility` (`Wait` false)
  and `Sockets` on `127.0.0.1` and `::1` only, port picked once from 22100-22999 and kept in
  `boxes/<box>/ssh.port`; no `RunAtLoad`. launchd accepts each connection and starts
  `kap_mac_daemon.py ssh <box>` as root with the connection on its standard input and output; its
  standard error is the log `/private/var/log/kaptyorka/ssh.<box>.log` (if launchd put the
  connection there too, the root step puts the log in its place first). Remote Login (Apple's sshd
  on port 22) is left as the person set it.
- **The root step**, the same three things as Linux's `ssh-pre`, in the same process before the
  hand-over: the rate limit (60 a minute per box, state in `/private/var/run/kaptyorka/ssh/<box>.state`),
  the quick look (relay and forwarder daemons running, else `repair_before_start`; the box helper
  started when it is not), and the full self-check (`outside_check` and one wallcheck in the box
  profile) at most every 10 minutes. It never reads or writes descriptors 0 and 1; whatever it
  starts gets `/dev/null` or a pipe. A refusal exits, the connection closes, the reason goes to
  `<box>.last` for `kaptyorka list`.
- **The hand-over.** Then it becomes the box user (its own group first, then the share group, as
  `kap_mac.popen_box`), and execs `sandbox-exec -f boxes/<box>/box.sb /usr/sbin/sshd -i -e -f
  boxes/<box>/sshd_config` with a box environment. The sshd_config is Linux's, but `ForceCommand`
  is `<kaptyorka's Python> -I ssh-gate --mac <forwarder port> <box temp folder>` (sshd gives a session
  no environment of its own): the gate sets the proxy to the box's forwarder, `NO_PROXY` empty,
  `TMPDIR`, and runs Apple's `/usr/libexec/sftp-server` for SFTP. The tool shims in `box-bin` run
  under kaptyorka's Python. The box profile gains one writable folder, `~/.orca-remote` (`kc.APP_DIRS`).
- **The network wall.** A Mac has no box-only loopback, so the box profile and pf are the wall:
  sshd's `-L` connects are made by the box user inside the box profile, which reaches on loopback
  only the box's forwarder port and its OpenCode port, and pf drops every other TCP/UDP packet of
  the box user. So `-L` reaches only ports the box owns, never the person's or another user's
  loopback services; nothing on loopback is opened for SSH. `-R`, `-D` out, agent, X11, tun and the
  pty are refused by sshd_config as on Linux.
- **claude over SSH.** The box helper holds the Claude token on a Mac too (enter's or the root
  step's `start_helper` hands it over on a descriptor), so the door is the Linux one: a socket in
  the box's runtime folder (`/private/var/run/kapbox/<box>/claude.sock`, which the profile lets the
  box bind), the client's folder by `F_GETPATH`, box-exec under kaptyorka's Python. No new root
  process reads box input. The helper stays up while an SSH connection is open: the profile hides
  every process outside its own sandbox (even the box's sshd), so it counts the established
  connections to the SSH port from `netstat` instead.
- **Opt-out, list, remove.** As Linux: `ssh.off`, `kaptyorka list` shows `SSH host box: on/off`,
  `kaptyorka ssh --remove` boots the daemon out, ends the box's sshd processes and removes the
  files; the installer's remove does the same; `kaptyorka leave` takes the block out as the person.

Weaker than Linux, stated plainly:

1. **Not run yet.** Nothing of this has run on a Mac: Apple's sshd (OpenSSH 9.8+ on macOS 15+,
   which re-execs `/usr/libexec/sshd-session` and sandboxes its pre-login child with its own
   Seatbelt call) may not run inside the box profile at all (a sandbox inside a sandbox), or may
   need rules the profile lacks. The mac-box rows `SSH-*` measure it; until they pass this is a
   design, not a wall.
2. **No own loopback.** On Linux `-L` reaches a whole private loopback; on a Mac only the
   forwarder and the OpenCode port. An app server that listens on another port in the box (Orca's,
   UNVERIFIED, test O-1) cannot be reached with `-L` until a fixed per-box range is measured and
   added to both the profile and pf. Opening loopback is not an option.
3. **One profile for sshd and the session.** sshd's pre-login parsing runs as the box user inside
   the box profile, as on Linux, but the profile is the box's chat profile (Seatbelt, which Apple
   does not document), not a namespace and seccomp.
4. **The self-check runs every 10 minutes, not per connection**, and wallcheck does not run in
   the session itself (as on Linux). Between checks a broken wall is found at the next chat start
   or check.
5. **Apple's SSH access list.** If the person limited Remote Login to some users, Apple's sshd
   may refuse the box user (its `com.apple.access_ssh` check); kaptyorka does not add the box user
   there (that would open port 22 to it). UNVERIFIED.
6. **The helper's count** comes from `netstat`: another local user's connection to the port also
   keeps the helper up (harmless: it only delays its idle end).
7. A session's shell (`/bin/zsh -c`) reads `/etc/zshenv`, whose kaptyorka hook sources a file the
   profile denies: the session may print one error line (row `SSH-STDERR` records it).

## 13. Decisions

1. Claude desktop: refused for now (it would pass the person's Claude sign-in into the box). Open
   again only after a manual test measures that sign-in's scope and lifetime.
2. openssh-server: installed with its service kept off and masked, only when kaptyorka installed it (10).
3. No extra download hosts in the allow list.
