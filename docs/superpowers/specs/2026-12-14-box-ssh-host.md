# The box as an SSH host (`box`) for GUI apps (design spec, 2026-12-14)

Status: design only, no code. Goal (approved): GUI apps (Orca, Claude desktop's Code tab, the
Codex app, Cursor/VS Code Remote-SSH) open a team folder through an SSH host `box`, so their agents
run in the box and are on the hub. Linux first (Ubuntu 24.04, OpenSSH 9.6, systemd 255). Names:
`alice`, box user `kap-alice`, `bob`, `proj-a`. "v2 4.4" = `~/field-sync/secure-design/07-design-v2.md`.

The v2 rule holds: assume every process in the box is hostile. The SSH door must give the box
nothing it cannot reach today, and let nobody but the person in.

## 1. Where the SSH server runs

**Decision: a private, unprivileged OpenSSH `sshd` per box, started per connection by systemd
inside the box's walls. The listening socket is on the host's `127.0.0.1` and `::1` only.**

- `kapbox-<box>-ssh.socket`: `ListenStream=127.0.0.1:<port>` and `[::1]:<port>`, `Accept=yes`,
  `MaxConnections=16`, no `NetworkNamespacePath=`: it listens in the host's namespace, which the box
  (own namespace, only `lo`) cannot reach. Port picked once from 22100-22999, kept in
  `/etc/kaptyorka/boxes/<box>/ssh.port`; systemd always holds it, so nobody else can take it.
- `kapbox-<box>-ssh@.service`, written from the same `kc.box_props()` list as chats and the
  helper, plus `StandardInput=socket`, `StandardOutput=socket`, `StandardError=journal` (sshd `-e`),
  `Requires=`/`After=kapbox-base@<box>.service kaptyorka-egress@<box>.socket`. Every session and all
  it starts (app servers, agents, git, shells, SFTP) gets the same user, mount view, network
  namespace, slice limits, system-call filter and `RuntimeMaxSec` as a chat. The accepted
  connection is a descriptor, so it crosses namespaces; `-L` targets resolve in the box's.
- `ExecStartPre=+.../kaptyorka/ssh-pre <box>` (root, outside the walls, reads nothing from the
  connection) does `enter`'s outside part: unfinished install, `repair`, `kr.outside_check`,
  `ensure_box_running`, `start_helper`; it writes wallcheck's host addresses and canaries to
  `/run/kapbox/<box>/pub/wallcheck.args` (root's; box reads only). On a problem the connection
  closes and `kaptyorka list` shows why (`/run/kaptyorka/ssh/<box>.last`). Then `wallcheck
  --args-file` runs inside the walls as today, and execs sshd; no wall, no sshd.
- Added for sshd: `TemporaryFileSystem=/run/sshd:ro` (Debian's sshd wants that folder; UNVERIFIED
  for non-root `-i`, test S-3). Host key `/etc/kaptyorka/boxes/<box>/ssh_host_ed25519_key`,
  `kap-alice` `0600` in a root folder, read-only in the box. The box can read it; harmless, as the
  box is the server anyway and systemd holds the port.

Why this one:
- All of sshd, pre-login parsing included, runs as the box inside the walls: an sshd bug gives the
  attacker the box, which this threat model already grants. Nothing new runs as root on the wire.
- Forwarding and SFTP run inside sshd's own process, here in the box's namespace and view: `-L`
  can only reach the box's `lo` and SFTP only the box's files, even with a wrong config line.
- The box cannot change the running sshd: `ptrace` is in the denied `@debug` group (and Yama
  `ptrace_scope=1` allows only descendants), its binary and config are read-only.

Rejected:
- **Root sshd (the system one, or a second one) + `ForceCommand` into `enter`.** Shells and exec
  could be wrapped, but `internal-sftp`, `-L` and stream-local forwarding run in the root-spawned
  `sshd-session` as `kap-alice` in the **host** namespace and view: one wrong `PermitOpen` and the
  box reaches alice's `localhost` servers and socket files (v2 A4). It also puts pre-login parsing
  as root on the laptop and edits the person's own sshd. Two jobs, two failure modes.
- **One shared sshd for all boxes:** must run as root to switch users. Same objection.
- **Dropbear:** fewer controls (no `Match`, no `PermitListen`), no built-in SFTP; OpenSSH is
  already on Ubuntu and macOS.
- **A Unix socket + `ProxyCommand` instead of a TCP port** (would allow a uid check): not proven
  that every app's SSH client honours `ProxyCommand`. Later hardening, like an nftables `skuid` rule.

## 2. Who may log in

- Only the key pair made for this: `~/.ssh/kaptyorka_box_ed25519` (`0600`, no passphrase, so
  apps reconnect without a prompt; Claude desktop docs: "reconnects on its own only where it can log
  in without a prompt"). It is made **by the person's own process**: `kaptyorka ssh` runs
  `ssh-keygen` as alice before any sudo. Root never writes in the person's home.
- The public half goes to root on standard input (`sudo -n hubchat-root ssh-key`), which accepts
  exactly one `ssh-ed25519` line, refuses a key equal to one of the box's own (git) keys, and
  writes `/etc/kaptyorka/boxes/<box>/authorized_keys` (root, `0644`):
  `restrict,pty,port-forwarding,permitopen="127.0.0.1:*",permitopen="localhost:*",permitopen="[::1]:*",from="127.0.0.1,::1" ssh-ed25519 AAAA... kaptyorka box alice`
  (`pty` only if test S-9 says an app needs it, see 7). The key file is outside the box home, so a
  box process cannot add its own key.
- No passwords, no PAM. Only from loopback (socket and `from=`). bob reaches the port but has no
  key; a key stolen from alice's home means her account is already lost (v2 2.3).

**The `Host box` entry.** Apps list hosts from `~/.ssh/config`, and the first value wins there, so
the entry goes before any `Host *` (else her `ForwardAgent yes` or `User` beats ours). A file in
`/etc/ssh/ssh_config.d` is read after hers, and an app's parser may skip `Include`, so: `kaptyorka ssh`, **running as alice** (no root write in
her home), puts this marked block at the top (`0600` if new, backup `config.kaptyorka-bak`, only
its own block replaced on rerun):

```
# kaptyorka box begin (made by `kaptyorka ssh`; `kaptyorka ssh off` removes it)
Host box
  HostName 127.0.0.1
  Port 22417
  User kap-alice
  IdentityFile ~/.ssh/kaptyorka_box_ed25519
  IdentitiesOnly yes
  IdentityAgent none
  HostKeyAlias kaptyorka-box-alice
  UserKnownHostsFile /etc/kaptyorka/boxes/alice/ssh_known_hosts
  StrictHostKeyChecking yes
  ForwardAgent no
  ForwardX11 no
  PermitLocalCommand no
Match all
# kaptyorka box end
```

`IdentitiesOnly` + `IdentityAgent none`: alice's other keys are never offered (a server learns
every public key offered). `Match all` puts her old top lines back in global scope. Root writes the
known-hosts file, so no first-use question. A `--separate` box gets `Host box-<name>`.

## 3. SSH features: the sshd_config

`/etc/kaptyorka/boxes/<box>/sshd_config` (root, `0644`, read-only in the box):

```
# -i: the connection comes from systemd. Safe defaults not repeated: Hostbased, Gateway, Banner.
HostKey /etc/kaptyorka/boxes/alice/ssh_host_ed25519_key
AllowUsers kap-alice
AuthorizedKeysFile /etc/kaptyorka/boxes/alice/authorized_keys
AuthenticationMethods publickey
PasswordAuthentication no
KbdInteractiveAuthentication no
UsePAM no
PermitRootLogin no
StrictModes yes
MaxAuthTries 3
LoginGraceTime 20
MaxSessions 10
ClientAliveInterval 30
ClientAliveCountMax 4
AllowTcpForwarding local                 # Cursor/VS Code: -L to their server in the box
PermitOpen 127.0.0.1:* localhost:* [::1]:*
AllowStreamLocalForwarding local         # Claude desktop reaches its helper's rpc.sock this way
PermitListen none
AllowAgentForwarding no
X11Forwarding no
PermitTunnel no
PermitUserRC no
PermitUserEnvironment no
AcceptEnv LANG LC_ALL
SetEnv PATH=/usr/local/libexec/kaptyorka/box-bin:/opt/kap-tools/bin:/usr/bin:/bin LANG=C.UTF-8 HTTPS_PROXY=http://127.0.0.1:3128 HTTP_PROXY=http://127.0.0.1:3128 ALL_PROXY=http://127.0.0.1:3128 CODEX_HOME=/var/lib/kap-team/kap-alice/home/state/codex
PermitTTY no                             # yes only if test S-9 shows an app needs it (see 7)
PrintMotd no
Subsystem sftp internal-sftp
LogLevel VERBOSE
```

Stream-local forwarding has no path allow list in sshd; acceptable, since sshd sees only the
box's view, whose socket files (relay, egress, mailboxes, the enter door of 4) every box process
already reaches, and the one connecting is the person. `-R`, agent, X11 and tun are refused by the
server (`-D` is local: `PermitOpen` and the box's `lo` bound it), so an app that asks (VS Code's
`remote.SSH.enableAgentForwarding`, an `-A`) gets a refusal, not a tunnel into alice's account.

## 4. Hub: identity, hooks, delivery, projects

Sessions over SSH do not pass through `enter` or `box-exec`, so nothing may depend on flags those
add. Each tool's hub wiring moves to files the tool reads on its own, bound read-only in the box:

- **Claude Code started by Claude desktop** (own binary in `~/.claude/remote/`, own flags,
  Desktop's sign-in): `/etc/claude-code/managed-settings.json` in the box view (today's hooks, deny
  list, `disableBypassPermissionsMode`, and the proxy in `env`: Desktop docs say proxy variables
  must be in settings `env`) and `managed-mcp.json` (kaptyorka's MCP only). Desktop docs: put a
  guardrail "on the remote machine" in managed settings; don't count on Desktop sending hooks.
  Re-read the managed-settings path in the docs before building (test C-1).
- **`claude`, `codex`, `cursor-agent`, `opencode`, `kimi` typed in an SSH shell or started by Orca**
  find root-owned shims first on `PATH` (`/usr/local/libexec/kaptyorka/box-bin/`). Each shim hands
  argv, an `O_PATH` descriptor of the current folder and its three stdio descriptors (SCM_RIGHTS)
  to a new root door, `/run/kaptyorka/enter/<box>.sock` (socket-activated, root, `SO_PEERCRED`
  must be the box user). The door runs `enter`'s own steps (flag allow list, team-folder check on
  the real path of that descriptor, self-check, `systemd-run` with the token as `OpenFile=`) with
  those descriptors as the chat's stdio. So the Claude box token stays unreadable to other box
  processes (`token_readable_problem` still holds), and these chats are the same as today's.
- **Codex app**: starts `codex app-server` over SSH stdio. That subcommand is refused by `enter`,
  so the shim lets exactly `codex app-server` (no other args) through to `box-exec`-style setup in
  the session (no token needed: Codex's sign-in is in `state/codex`, already box-readable, v2
  decision). Codex's managed `requirements.toml` and hooks already apply. Delivery is pull (hooks at
  turn start): the helper cannot reach an app-server it did not start.
- **Cursor / VS Code Remote-SSH**: the editor's agent talks to Cursor from the laptop; its tools
  run in the box through `~/.cursor-server`. Locked `~/.cursor/hooks.json` and `mcp.json` apply
  if Cursor runs hooks on the remote (UNVERIFIED, test K-1); otherwise such chats are not on the
  hub, and `kaptyorka ssh` says so.
- **Identity, projects**: unchanged. The helper learns chats from hooks (session id, folder,
  mailbox socket) and `chat_pid`'s ancestor fallback. `team_place(cwd)` maps
  `/srv/team/alice/proj-a/...` to the project, so the app opens that path (the box home is no
  project). Push where today's works (Claude mailbox, OpenCode, door-started Codex); pull elsewhere.

## 5. Team folders only

Confirmed from `kc.box_props()`: an empty root plus `/usr`, `/bin`, `/lib*`, `/etc/ssl`, a few
`/etc` files, its own `passwd`/`group`, `/opt/kap-tools`, `/opt/kaptyorka/box`, kaptyorka's box
configs, own `/tmp`, `/dev/shm`, `/run/kapbox`, the two doors, `/srv/team/alice` (this box's
folders) and `_memory`. No `/home`, `/run/user`, D-Bus, host `lo` or cgroup tree. The box home (`/var/lib/kap-team/kap-alice/home`) is read-only except its state
folders: the tools' own sign-ins (Codex, OpenCode, Cursor, Kimi), the box's git key
(`state/ssh`), caches. **New writable folders** for the app servers: `.claude` (Desktop's
`~/.claude/remote`, about 1 GB), `.cursor-server`, `.vscode-server`, `.orca-remote`. They hold
code the box can change; that code runs only in the box, so it is no new reach (see 7 for what it
can say to the app).

## 6. Downloads

**Decision: no new allow-list hosts. Rely on each app's upload-from-laptop path.** Claude
desktop: "If the machine can't download Claude Code, Desktop downloads it on your computer and
uploads it" (docs). Cursor/VS Code: local server download (`remote.SSH.localServerDownload`) and
local extension download. Codex: `codex` is already installed in the box (`/opt/kap-tools`).
Orca: UNVERIFIED (test O-1); if it has no upload path, Orca waits for a measured host list.
The other choice costs: each download host (Cursor/Microsoft/Orca CDN and blob hosts, to be
measured) is a road out for team data, often a general file host. Traffic that ignores
`HTTPS_PROXY` just fails: the box has no route.

## 7. Terminal filter and flag allow list do not apply

- **Flags.** Apps pick their tools' flags. Risk: a flag switches off a hub rule (bypass mode,
  extra MCP, remote control); not personal data, the walls are the OS's. Mitigation: the rules move
  into each tool's managed read-only files (4); shimmed CLIs keep the allow list.
- **tty-filter.** Box output reaches the app's terminal widget (or a terminal running `ssh box`)
  unfiltered: OSC 52 clipboard writes, report-back answers, file-transfer codes. A filter cannot
  sit in the encrypted stream, and one inside the box is the box's. Mitigation: `PermitTTY no`, so
  `ssh box` gives no shell (terminals keep the filtered launcher); `pty` is turned on only for an
  app that needs it and whose widget ignores the T-1..T-4 codes (test S-9). Stated limit: a GUI app trusts its remote server more than a terminal
  trusts output (open-URL requests, auto port forwards to the person's `localhost`), so a hostile
  box can still show the person false text or links; it cannot read or write anything of hers.

## 8. Commands

- `kaptyorka ssh`: key (if missing), registers it, writes the block, starts the socket, prints
  `Connect your app to host "box", then open: proj-a -> /srv/team/alice/proj-a`. Safe to rerun.
  `kaptyorka ssh off`: removes block, registration and socket, ends sessions (key file kept).
- `kaptyorka list`: one line `SSH: box (127.0.0.1:22417), 2 connections` or `SSH: off (kaptyorka
  ssh)`; `-v` adds the key fingerprint, each connection's start time, and the last refusal.
- Updates count SSH connections as chats (they wait); `list` says which windows to close.

## 9. Test plan

Container: `tests/secure/slice-ssh.sh` (systemd container, like slice2/3), rows in
`slice-ssh-results.tsv`, run by `test_secure_container_slow.py -k ssh`. Real `ssh`/`sftp` client:
S-1 `ssh box true` and `ssh box id` (kap-alice); S-2 `sftp` put/get in `/srv/team/alice/proj-a`;
S-3 sshd starts non-root with `/run/sshd` tmpfs; S-4 `-L 9000:127.0.0.1:<box port>` reaches a
server in the box; S-5 `-L` to `10.0.0.1:22`, to an outside host, and to a host `lo` server:
refused; S-6 `-R` and `-D` to outside: refused; S-7 `-A`: no `SSH_AUTH_SOCK` in the box; S-8
password, bob's key, alice's own other key, a box-planted key: refused; S-9 `ssh -t box`: no pty
(and the T-1..T-4 strings for the later pty case); S-10 reads of `/home/alice` canaries,
`/run/user`, D-Bus via exec and SFTP: denied; S-11 `curl` through the proxy to a non-listed host
and direct without proxy: denied, a listed host works; S-12 `PATH`/`SetEnv` reach the session,
`AcceptEnv` drops other variables; S-13 a missing wall (no netns): ssh-pre refuses, `list` shows
why; S-14 wallcheck inside each session, `systemd-cgls` shows it under the box slice; S-15 the box
cannot bind or reach the host port; S-16 shim + enter door: flag allow list, token not readable
from another box process, cwd outside team folders refused; S-17 update waits for a connection.
C-1 a sandboxed `claude` in a session loads the managed settings, hooks and MCP (slow, real
claude, beside nothing else).

Manual, on a real laptop (each app once, results kept with the slice file): connect to `box`, open
`/srv/team/alice/proj-a`, run an agent, see it on the hub page under proj-a, send it a message
(push or next turn as in 4), run a terminal command, edit a file, close and reconnect. Per app:
Claude desktop (install via upload fallback; what token reaches the box, its scope and lifetime;
sign-in expiry), Cursor (local server download; `-L`; hooks on remote, K-1; agent forwarding
refused, no prompt), Orca (O-1: forwarding needs, upload path, its terminals with S-9), Codex app
(app-server over SSH, sign-in from `state/codex`). Plus: `~/.ssh/config` with a `Host *` that sets
`User`/`ForwardAgent yes` still lands as kap-alice with no agent.

## 10. macOS (later): what differs

A LaunchDaemon (`inetdCompatibility`, `Sockets` on `127.0.0.1`/`::1`, `UserName kap-alice`) runs
Apple's `sshd -i` under the box's sandbox profile (v2 10); Remote Login is left as set. The profile
must allow exec in the app-server folders. No own `lo`: `-L` to `127.0.0.1` is the host's, so
the profile's port rules are the wall and `PermitOpen` names only box ports. Weaker, as v2 10.3.

## 11. Open questions for Narek

1. Claude desktop sends **your own Claude sign-in** into the box (docs: Claude Code there "gets its
   sign-in to your Claude account from Desktop"; its scope is not documented). A hostile box could
   use it while the session lives, for whatever that sign-in allows. Today the box only ever holds an
   inference-only setup token. Recommended: ship `box` for Orca, Cursor and Codex first, and turn
   Claude desktop on only after the manual test measures that token's scope and lifetime. Yes?
2. A laptop without `openssh-server` needs it for the binary, and on Ubuntu 24.04 installing it
   also switches on a system SSH server on port 22 for the whole network (package default). Recommended: `kaptyorka ssh`
   installs it with that service kept off (masked only if kaptyorka installed it); a person who
   already runs their own SSH server keeps it as is. Yes?
3. App downloads come from the laptop and are uploaded, so the first connect is slower and Orca
   may not work until measured. Recommended: no extra download hosts in the allow list. Yes?
