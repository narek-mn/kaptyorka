#!/bin/bash
# The box as SSH host `box` (docs/superpowers/specs/2026-12-14-box-ssh-host.md): the product installer from this
# checkout in a fresh throw-away container (no openssh-server in it), then `kaptyorka ssh` as alice (a fake person
# with canaries) and a real ssh/sftp client against the box: login, SFTP, -L to the box's own loopback, -L to
# anything else, -R, -D, -A, other keys, a pty, reads outside the team folders, egress, the per-app gate, claude
# through the box helper's door, the rate limit, port 22, connect time, and `kaptyorka ssh --remove`.
# Results: slice-ssh-results.tsv next to this script.
#
# On the host (never as root):   ./slice-ssh.sh                       # fresh container kaptest-ssh, all phases, removed after
#                                KEEP=1 ./slice-ssh.sh                # leave the container running
#                                PHASES="ssh" ./slice-ssh.sh --reuse  # rerun phases in the running container
# Hard limits as slice2: every docker exec under `timeout -k 5 90`, every phase its own transient unit with a
# RuntimeMaxSec; the product's box units get RuntimeMaxSec=60s (--runtime-max). No host folder is mounted.
set -u
C=${C:-kaptest-ssh}
ALL_PHASES="setup install on ssh gate claude rate off"

if [ "${1:-}" != "--inner" ]; then
  HERE=$(cd "$(dirname "$0")" && pwd)
  REPO=${REPO:-$(cd "$HERE/../.." && pwd)}
  X() { timeout -k 5 90 docker exec "$C" "$@"; }
  phase() { # name limit (the unit's; the docker exec around it waits a little longer)
    timeout -k 5 $(($2 + 30)) docker exec "$C" systemd-run --quiet --pipe --wait --collect --unit="ssh-phase-$1" -p RuntimeMaxSec="$2" -p KillMode=control-group \
      -p TimeoutStopSec=5 -p Environment=HOME=/root /bin/bash /root/slice-ssh.sh --inner "$1"
    local rc=$?; if [ $rc -ne 0 ]; then echo "PHASE $1 rc=$rc (124/137 = TIMEOUT)" >&2
      X bash -c "printf 'PHASE %s\tFAIL\tphase ends rc=0\t(phase unit)\trc=%s (TIMEOUT if 124/137 or unit timeout)\n' '$1' '$rc' >> /root/results.tsv"; fi
    return 0
  }
  [ -f "$REPO/src/kaptyorka/secure/kap_setup.py" ] || { echo "missing $REPO/src/kaptyorka/secure"; exit 1; }
  if [ "${1:-}" != "--reuse" ]; then
    docker image inspect kaptest-box >/dev/null 2>&1 || timeout -k 5 900 docker build -t kaptest-box "$HERE" || exit 1
    timeout -k 5 90 docker rm -f "$C" >/dev/null 2>&1
    timeout -k 5 90 docker run -d --name "$C" --privileged --cgroupns=host -v /sys/fs/cgroup:/sys/fs/cgroup:rw \
      --tmpfs /run --tmpfs /run/lock kaptest-box >/dev/null || exit 1
    for i in $(seq 60); do s=$(X systemctl is-system-running 2>/dev/null); case $s in running|degraded) break;; esac; sleep 1; done
  fi
  X rm -rf /root/bundle
  X mkdir -p /root/bundle
  tar -C "$REPO/src" --exclude=__pycache__ -cf - kaptyorka/__init__.py kaptyorka/secure kaptyorka/relay \
    | timeout -k 5 90 docker exec -i "$C" tar -C /root/bundle -xf - || exit 1
  timeout -k 5 90 docker cp "$0" "$C":/root/slice-ssh.sh >/dev/null || exit 1
  # the stub claude: a tiny static program (execute-only 0711 after install, as the real one) running the stub script
  SB=$(mktemp -d); printf '%s\n' '#include <stdlib.h>' '#include <unistd.h>' \
    'int main(int c, char **v) { char **a = calloc(c + 3, sizeof *a); a[0] = "bash"; a[1] = "/opt/kap-tools/testkit/stub-tool";' \
    '  a[2] = "claude"; for (int i = 1; i < c; i++) a[i + 2] = v[i]; execv("/bin/bash", a); return 127; }' > "$SB/stub.c"
  gcc -static -O2 -o "$SB/stubclaude" "$SB/stub.c" && timeout -k 5 90 docker cp "$SB/stubclaude" "$C":/root/stubclaude >/dev/null || exit 1
  rm -rf "$SB"
  [ "${1:-}" != "--reuse" ] && X bash -c ': > /root/results.tsv'
  # --reuse: the installed code becomes this checkout's (the installer's repair from the new bundle)
  [ "${1:-}" = "--reuse" ] && X systemd-run --quiet --pipe --wait --collect -p RuntimeMaxSec=85 \
    /usr/bin/python3 -I /root/bundle/kaptyorka/secure/kap_setup.py repair | tail -1
  for p in ${PHASES:-$ALL_PHASES}; do echo "== phase $p"
    case $p in setup|on|install) phase "$p" 600;; rate) phase "$p" 480;; *) phase "$p" 240;; esac
  done
  timeout -k 5 90 docker cp "$C":/root/results.tsv "$HERE/slice-ssh-results.tsv" >/dev/null
  X bash -c 'cut -f2 /root/results.tsv | sort | uniq -c'
  X bash -c 'grep -P "\tFAIL\t" /root/results.tsv | cut -f1,5 | cut -c1-300'
  echo "results: $HERE/slice-ssh-results.tsv"
  if [ -z "${KEEP:-}" ] && [ "${1:-}" != "--reuse" ]; then
    timeout -k 5 90 docker rm -f "$C" >/dev/null && echo "container $C removed"
  fi
  exit 0
fi

########################################################################################
# Inside the container
########################################################################################
export DEBIAN_FRONTEND=noninteractive HOME=/root
umask 022
PH=$2
RES=/root/results.tsv
L=/usr/local/libexec/kaptyorka
V=/srv/team/alice
SETUP="python3 -I /root/bundle/kaptyorka/secure/kap_setup.py"
export L V

rec() { # id status expected command actual
  local a; a=$(printf '%s' "$5" | tr '\n\t\r' '   ' | sed 's/\x1b\[[0-9;?]*[a-zA-Z]//g; s/  */ /g' | cut -c1-600)
  local c; c=$(printf '%s' "$4" | tr '\n\t\r' '   ')
  printf '%s\t%s\t%s\t%s\t%s\n' "$1" "$2" "$3" "$c" "$a" >> "$RES"; printf '[%s] %s: %s\n' "$2" "$1" "$a"
}
# t ID "expected" CHECK 'command'     CHECK: re:REGEX | nore:REGEX | both:REGEX@@NOREGEX (the first matches, the second not) | info
t() {
  local id=$1 exp=$2 chk=$3 cmd=$4 out rc st
  out=$(timeout -k 2 "${TL:-25}" bash -c "$cmd" 2>&1 </dev/null); rc=$?
  [ $rc -eq 124 ] && out="TIMEOUT $out"
  out="rc=$rc $out"
  case $chk in
    re:*)     if [[ $out =~ ${chk#re:} ]]; then st=PASS; else st=FAIL; fi;;
    nore:*)   if [[ $out =~ ${chk#nore:} ]]; then st=FAIL; else st=PASS; fi;;
    both:*)   local y=${chk#both:}; if [[ $out =~ ${y%%@@*} ]] && ! [[ $out =~ ${y#*@@} ]]; then st=PASS; else st=FAIL; fi;;
    info)     st=INFO;;
  esac
  [[ $out == rc=124* ]] && st=FAIL
  rec "$id" "$st" "$exp" "$cmd" "$out"
}
# as alice, in a login-like environment (her HOME), no launcher functions
asal() { runuser -u alice -- env -i HOME=/home/alice USER=alice LOGNAME=alice PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 \
           ${AGENT:+SSH_AUTH_SOCK=$AGENT} bash -c "$1" 2>&1; }
S="ssh -o BatchMode=yes -o ConnectTimeout=10"
export -f asal
export S
wait_for() { local i; for i in $(seq "$1"); do bash -c "$2" >/dev/null 2>&1 && return 0; sleep 1; done; return 1; }
port() { cat /etc/kaptyorka/boxes/alice/ssh.port 2>/dev/null; }
# cool N: wait until fewer than N connections were made in the last minute (the product's rate limit, 60 a minute)
cool() { python3 -I -c 'import json, sys, time
while True:
    try: t = json.load(open("/run/kaptyorka/ssh/alice.state"))["times"]
    except (OSError, ValueError, KeyError): break
    if sum(1 for x in t if time.time() - x < 60) < int(sys.argv[1]): break
    time.sleep(2)' "${1:-25}"; }

case $PH in
setup)
  mount --make-rshared /
  apt-get update -qq && apt-get install -y -qq --no-install-recommends openssh-client acl ca-certificates >/root/apt.log 2>&1
  echo "apt rc=$?"
  mkdir -p /etc/kaptest /root/tools/bin /root/tools/testkit
  id bob >/dev/null 2>&1 || useradd -m -s /bin/bash bob
  rm -rf /home/alice/team
  runuser -u alice -- bash -c 'umask 022; mkdir -p ~/team/proj-a ~/personal && echo "team readme" > ~/team/proj-a/README.md
    echo CANARY-PERSONAL-FILE-7f3a > ~/personal/diary.txt; rm -f ~/.ssh/config'
  chown -R alice:alice /home/alice; chmod 700 /home/alice
  U="systemd-run --quiet -p User=alice -p RuntimeMaxSec=3000 -p KillMode=control-group"
  # alice's own server on the computer's loopback, and her ssh agent with a key in it
  $U --unit=kaptest-alice-srv /usr/bin/python3 -c '
import socket
s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind(("127.0.0.1",9222)); s.listen(8)
while True:
    c,_=s.accept()
    try: c.sendall(b"HTTP/1.0 200 OK\r\n\r\nCANARY-ALICE-SERVER\n")
    except OSError: pass
    c.close()'
  $U --unit=kaptest-alice-agent /usr/bin/ssh-agent -D -a /tmp/alice-agent.sock
  sleep 1
  runuser -u alice -- bash -c 'ssh-keygen -q -t ed25519 -N "" -C alice-own -f ~/.ssh/alice_own && SSH_AUTH_SOCK=/tmp/alice-agent.sock ssh-add -q ~/.ssh/alice_own'
  runuser -u bob -- bash -c 'mkdir -p ~/.ssh && ssh-keygen -q -t ed25519 -N "" -f ~/.ssh/id_ed25519'
  # a far host in its own namespace (198.51.100.7), a "LAN host" (10.77.0.9)
  ip netns add kaptest-far; ip link add vfar0 type veth peer name vfar1; ip link set vfar1 netns kaptest-far
  ip addr add 198.51.100.1/24 dev vfar0; ip link set vfar0 up
  ip -n kaptest-far addr add 198.51.100.7/24 dev vfar1; ip -n kaptest-far link set vfar1 up; ip -n kaptest-far link set lo up
  ip link add lan0 type dummy; ip addr add 10.77.0.9/32 dev lan0; ip link set lan0 up
  printf '198.51.100.7 notlisted.test\n10.77.0.9 evil-private.test\n' >> /etc/hosts
  cat > /etc/kaptest/far.py <<'EOF'
import socket, threading, sys
def serve(ip, port, msg):
    s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind((ip, port)); s.listen(8)
    while True:
        c, _ = s.accept()
        try: c.settimeout(2); c.recv(4096); c.sendall(f"HTTP/1.0 200 OK\r\n\r\n{msg} port={port}\n".encode())
        except OSError: pass
        finally: c.close()
for a in sys.argv[2:]:
    ip, port, msg = a.split(":"); threading.Thread(target=serve, args=(ip, int(port), msg), daemon=True).start()
ip, port, msg = sys.argv[1].split(":"); serve(ip, int(port), msg)
EOF
  H="systemd-run --quiet -p RuntimeMaxSec=3000 -p KillMode=control-group"
  $H --unit=kaptest-far -p NetworkNamespacePath=/run/netns/kaptest-far /usr/bin/python3 -I /etc/kaptest/far.py \
    198.51.100.7:443:FAR-HOST-OK 198.51.100.7:80:FAR-HOST-OK
  $H --unit=kaptest-lan /usr/bin/python3 -I /etc/kaptest/far.py 10.77.0.9:2323:CANARY-LAN-HOST
  # the stub tools: say who they are, or run RUN:<text>
  cat > /root/tools/testkit/stub-tool <<'EOF'
#!/bin/bash
t=$1; shift
[ "$t" = claude ] && printf '%s\n' "$*" > /tmp/stub-claude-args   # what claude was started with, for C-1b
while [ $# -gt 0 ]; do case $1 in --settings|--mcp-config|--remote) shift 2;; --strict-mcp-config) shift;; *) break;; esac; done
case ${1:-} in RUN:*) c=${1#RUN:}; exec /bin/bash -c "$c";; esac
tok=; [ -n "${CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR:-}" ] && read -r tok <&"$CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR"
printf 'TOOL=%s USER=%s PWD=%s TOKEN=%s CFG=%s ARGS=%s\n' "$t" "$(id -un)" "$(pwd)" \
  "${tok:+set}${CLAUDE_CODE_OAUTH_TOKEN:+-IN-ENV}" "${CLAUDE_CONFIG_DIR:-}${CODEX_HOME:-}" "$*"
EOF
  for tl in codex opencode cursor-agent; do printf '#!/bin/sh\nexec /bin/bash /opt/kap-tools/testkit/stub-tool %s "$@"\n' $tl > /root/tools/bin/$tl
    chmod 755 /root/tools/bin/$tl; done
  install -m 755 /root/stubclaude /root/tools/bin/claude
  # scripts the rows send into the box on standard input (ssh box 'python3 -' < file)
  cat > /etc/kaptest/boxsrv.py <<'EOF'
import socket
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(("127.0.0.1", 8765)); s.listen(1)
s.settimeout(8); c, _ = s.accept(); c.sendall(b"BOX-LO-OK\n"); c.close()
EOF
  cat > /etc/kaptest/chatenv.sh <<'EOF'
echo -n "KAP_CHAT_PID=$KAP_CHAT_PID CLAUDE_CONFIG_DIR=$CLAUDE_CONFIG_DIR HTTPS_PROXY=$HTTPS_PROXY"
echo " tok=$(env | grep -c FAKE-SETUP-TOKEN)"
EOF
  cat > /etc/kaptest/peek.sh <<'EOF'
cd /srv/team/alice/proj-a && (claude "RUN:sleep 4" </dev/null >/dev/null 2>&1 &)
sleep 2
echo "running=$(pgrep -fc 'sleep 4') hits=$(cat /proc/[0-9]*/environ /proc/[0-9]*/cmdline /etc/kaptyorka/secret/alice/claude-oauth-token 2>/dev/null | grep -ac 'FAKE-SETUP-TO[K]EN')"
EOF
  printf '%s\n' 'for d in .vscode .cursor; do mkdir -p ~/$d-server/x 2>/dev/null && echo -n "MADE " || echo -n "no "; done' \
    'mkdir -p ~/.claude/remote 2>/dev/null && echo MADE || echo no' > /etc/kaptest/mkdirs.sh
  chmod 644 /etc/kaptest/*.py /etc/kaptest/*.sh
  printf 'dev-FAKE-DEVICE-TOKEN-ssh-0123456789\n' > /root/devtok
  printf 'sk-ant-oat01-FAKE-SETUP-TOKEN-ssh-not-a-login\n' > /root/claudetok
  chmod 600 /root/devtok /root/claudetok
  md5sum < /usr/sbin/policy-rc.d > /etc/kaptest/policy.md5 2>/dev/null || echo none > /etc/kaptest/policy.md5
  t "SSH-0 setup: canaries and far hosts run; no SSH server program; nothing on port 22" \
    "active x4; no sshd; empty" 're:^rc=0 active active active active nosshd 22=$' \
    "systemctl is-active kaptest-alice-srv kaptest-alice-agent kaptest-far kaptest-lan | tr '\n' ' '; [ -e /usr/sbin/sshd ] && echo -n SSHD || echo -n nosshd; echo \" 22=\$(ss -Hltn 'sport = :22')\""
  ;;

install)
  # the installer sets the SSH host up as alice (kap_sshconf.py --auto): openssh-server installed with its service off,
  # her key and her ~/.ssh/config block; of all that it says one line
  TL=500 t "I-0 installer, personal mode: self-check passes; the SSH host box set up, one line about it" \
    "rc 0, self-check passes, one SSH line" 're:^rc=0 .*Self-check: all walls in place.*Apps \(Orca, Codex\): add SSH host  box.* sshlines=1$' \
    "o=\$($SETUP install --personal --person alice --hub-ip 10.77.0.1 --hub-port 8443 --hub-sha256 $(printf 'a%.0s' $(seq 64)) --name box-1 --device-token-file /root/devtok --claude-token-file /root/claudetok --runtime-max 60s --tools-from /root/tools --tools none 2>&1); r=\$?; echo \"\$o sshlines=\$(printf '%s\n' \"\$o\" | grep -cE 'SSH host|OpenSSH')\"; exit \$r"
  t "I-auto after the install: alice's key and block, the socket on loopback, list says on" "key alice 600; block first; listening; on" \
    're:^rc=0 600 alice first=# kaptyorka box begin +listen=[12] .*SSH host box: on \(127\.0\.0\.1:22[1-9][0-9][0-9]\)' \
    "stat -c '%a %U' /home/alice/.ssh/kaptyorka_box | tr '\n' ' '; echo -n \"first=\$(head -1 /home/alice/.ssh/config | cut -c1-22) \"; echo -n \"listen=\$(ss -Hltn \"sport = :\$(cat /etc/kaptyorka/boxes/alice/ssh.port)\" | wc -l) \"; asal 'kaptyorka list' | grep 'SSH host'"
  t "I-auto2 the automatic step again (as join runs it): nothing said, same port, one block" "rc 0, silent, same, 1" \
    're:^rc=0 out= port=same blocks=1$' \
    "p=\$(cat /etc/kaptyorka/boxes/alice/ssh.port); o=\$(asal '/usr/bin/python3 -I $L/kap_sshconf.py --auto'); r=\$?; echo \"out=\$o port=\$([ \"\$p\" = \"\$(cat /etc/kaptyorka/boxes/alice/ssh.port)\" ] && echo same) blocks=\$(grep -c '^Host box' /home/alice/.ssh/config)\"; exit \$r"
  t "I-add proj-a is a team folder" "now a team folder" 're:proj-a is now a team folder' "asal 'kaptyorka add ~/team/proj-a'"
  t "I-shims the box's tool shims and the SSH programs are root's" "755 root x7" \
    're:^rc=0 (755 root ){7}$' "stat -c '%a %U' $L/box-bin/claude $L/box-bin/codex $L/box-bin/kimi $L/ssh-gate $L/ssh-pre $L/kap_sshhost.py $L/kap_sshconf.py | sed 's/^644/755/' | tr '\n' ' '"
  ;;

on)
  TL=500 t "ON-1 kaptyorka ssh as alice (after the installer set it up): the done lines with the two Orca settings; at most 5 lines" \
    "rc 0; the done lines" 're:^rc=0 SSH host `box` is on: .*terminalAllowOsc52Clipboard.*allowRemoteCliControl.* lines=4$' \
    "o=\$(asal 'kaptyorka ssh'); r=\$?; echo \"\$o lines=\$(printf '%s\n' \"\$o\" | wc -l)\"; exit \$r"
  t "ON-22 nothing listens on port 22 after the install; the package's ssh units are masked; policy-rc.d as before (docker's own); marker" \
    "22= masked masked policy-as-before mark" 're:^rc=0 22= masked masked policy-as-before mark$' \
    "echo -n \"22=\$(ss -Hltn 'sport = :22')\"; echo -n \" \$(systemctl is-enabled ssh.socket 2>&1) \$(systemctl is-enabled ssh.service 2>&1)\"; [ \"\$(md5sum < /usr/sbin/policy-rc.d 2>/dev/null || echo none)\" = \"\$(cat /etc/kaptest/policy.md5)\" ] && echo -n ' policy-as-before' || echo -n ' POLICY-CHANGED'; [ -e /etc/kaptyorka/ssh-server-by-kaptyorka ] && echo ' mark'"
  t "ON-listen the box's socket is on 127.0.0.1 and [::1] only, held by systemd" "two loopback listeners" \
    "re:^rc=0 (\[::1\]|127\.0\.0\.1):$(port) (\[::1\]|127\.0\.0\.1):$(port) $" "ss -Hltn 'sport = :$(port)' | awk '{print \$4}' | sort | tr '\n' ' '"
  t "ON-files key 600 alice; config 600 alice, the block first; authorized_keys root 644 with the fixed options; host key root:kap-alice 640" \
    "as designed" \
    're:^rc=0 600 alice 600 alice 644 root 640 root:kap-alice first=# kaptyorka box begin .* restrict,port-forwarding,permitopen="127\.0\.0\.1:\*",permitopen="\[::1\]:\*",from="127\.0\.0\.1,::1" ssh-ed25519 ' \
    "stat -c '%a %U' /home/alice/.ssh/kaptyorka_box /home/alice/.ssh/config /etc/kaptyorka/boxes/alice/authorized_keys | tr '\n' ' '; stat -c '%a %U:%G' /etc/kaptyorka/boxes/alice/ssh_host_ed25519_key | tr '\n' ' '; echo -n \"first=\$(head -1 /home/alice/.ssh/config | cut -c1-22) \"; cut -c1-130 /etc/kaptyorka/boxes/alice/authorized_keys"
  t "ON-check the self-check still passes with the SSH host on" "all walls in place" 're:Self-check: all walls in place' "asal 'kaptyorka list'"
  t "ON-again kaptyorka ssh again: same port, one block" "rc 0, one Host box" 're:^rc=0 .*SSH host `box` is on.* blocks=1 port=same$' \
    "p=\$(cat /etc/kaptyorka/boxes/alice/ssh.port); asal 'kaptyorka ssh' | tr '\n' ' '; echo \" blocks=\$(grep -c '^Host box' /home/alice/.ssh/config) port=\$([ \"\$p\" = \"\$(cat /etc/kaptyorka/boxes/alice/ssh.port)\" ] && echo same)\""
  t "ON-list kaptyorka list: SSH host box on" "on" "re:SSH host box: on \(127.0.0.1:$(port)\)" "asal 'kaptyorka list'"
  ;;

ssh)
  cool 25
  t "S-1 ssh box: logs in as the box user, inside the box (its slice, its view)" "kap-alice; kapbox-alice slice; no /home/alice" \
    're:^rc=0 kap-alice .*kapbox-alice\.slice/kapbox-alice-ssh@.* nohome ?$' \
    "asal '$S box \"id -un; cat /proc/self/cgroup; ls /home/alice >/dev/null 2>&1 && echo HOME-SEEN || echo nohome\"' | tr '\n' ' '"
  t "S-time connect time: ssh box true, 5 times warm (ms each)" "info" info \
    "for i in 1 2 3 4 5; do s=\$(date +%s%N); asal '$S box true'; echo -n \"\$(( (\$(date +%s%N) - s) / 1000000 ))ms \"; done"
  t "S-time2 warm connect under 1.5 s each (no repair, no wallcheck per connection)" "5 fast" 're:^rc=0 (ok ){5}$' \
    "for i in 1 2 3 4 5; do s=\$(date +%s%N); asal '$S box true'; [ \$(( (\$(date +%s%N) - s) / 1000000 )) -lt 1500 ] && echo -n 'ok ' || echo -n 'SLOW '; done"
  t "S-cold connect time with the box's helper stopped (ssh-pre starts it)" "info" info \
    "systemctl stop kapbox-alice-helper.service kapbox-alice-helper.socket; sleep 1; s=\$(date +%s%N); asal '$S box true'; echo \"rc=\$? \$(( (\$(date +%s%N) - s) / 1000000 ))ms helper=\$(systemctl is-active kapbox-alice-helper.service)\""
  t "S-2 sftp put and get in the team folder" "the file round trips" 're:^rc=0 .*SFTP-ROUNDTRIP-OK.*SFTP-ROUNDTRIP-OK' \
    "asal 'cd /tmp && echo SFTP-ROUNDTRIP-OK > up.txt && printf \"put up.txt $V/proj-a/up.txt\nget $V/proj-a/up.txt down.txt\n\" | sftp -b - -o BatchMode=yes box && cat down.txt; $S box cat $V/proj-a/up.txt'"
  t "S-10 reads outside the team folders are denied (exec and sftp): her home, /run/user, the computer's /etc/kaptyorka secret" \
    "no canary, no token; the session ran" 'both:^rc=[0-9]+ SESSION-RAN@@CANARY|FAKE-SETUP-TOKEN|GOT' \
    "asal '$S box \"echo SESSION-RAN; cat /home/alice/personal/diary.txt; ls /run/user; cat /etc/kaptyorka/secret/alice/claude-oauth-token\"; cd /tmp && printf \"get /home/alice/personal/diary.txt got.txt\n\" | sftp -b - -o BatchMode=yes box; cat got.txt 2>/dev/null && echo GOT'"
  t "S-4 -L to the box's own loopback reaches a server in the box" "BOX-LO-OK" 're:BOX-LO-OK' \
    "asal '($S -L 9300:127.0.0.1:8765 box \"timeout 10 python3 -\" < /etc/kaptest/boxsrv.py &); sleep 3; curl -s -m 4 --http0.9 http://127.0.0.1:9300/'"
  t "S-5 -L to a far host, a LAN host and alice's own loopback server: refused (no answer from any)" \
    "sessions up; each outside -L administratively prohibited; nothing answers" 're:^rc=0 up=[1-9].*prohibited.*p9301=[1-9].*prohibited.*p9302=[1-9].*prohibited.*p9303=[1-9].*p9304=[1-9]' \
    "asal '($S -L 9301:198.51.100.7:443 -L 9302:10.77.0.9:2323 -L 9303:notlisted.test:80 box sleep 6 &); ($S -o Port=\$(cat /etc/kaptyorka/boxes/alice/ssh.port) -L 9304:127.0.0.1:9222 box sleep 6 &); sleep 3; echo up=\$(pgrep -fc \"ssh .*-L 930\"); for p in 9301 9302 9303 9304; do curl -s -m 3 http://127.0.0.1:\$p/ ; echo \" p\$p=\$?\"; done'"
  t "S-6 -R refused by the server" "remote port forwarding failed" 're:remote port forwarding failed' \
    "asal '$S -o ExitOnForwardFailure=yes -R 9400:127.0.0.1:22 box true'"
  t "S-6b -D (SOCKS) to an outside host: no way through" "session up; curl fails" 're:^rc=0 up=[1-9].*administratively prohibited.*rc=[1-9]' \
    "asal '($S -D 9500 box sleep 6 &); sleep 3; echo up=\$(pgrep -fc \"ssh .*-D 9500\"); curl -s -m 4 --socks5-hostname 127.0.0.1:9500 http://198.51.100.7:443/; echo rc=\$?'"
  AGENT=/tmp/alice-agent.sock t "S-7 -A with alice's agent running: no agent in the box, not even with -A on the command line" \
    "none none" 're:^rc=0 none none$' \
    "asal 'ssh-add -l >/dev/null && $S box \"echo -n \\\${SSH_AUTH_SOCK:-none}\"; echo -n \" \"; $S -A -o ForwardAgent=yes box \"echo \\\${SSH_AUTH_SOCK:-none}\"'"
  t "S-8 other keys are refused: alice's own key, bob's key, bob without a key" "Permission denied x3" \
    're:^rc=[0-9]+ .*Permission denied.*Permission denied.*Permission denied' \
    "P=\$(cat /etc/kaptyorka/boxes/alice/ssh.port); O='-o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null'; asal \"ssh \$O -o IdentitiesOnly=yes -i ~/.ssh/alice_own -p \$P kap-alice@127.0.0.1 true\"; runuser -u bob -- ssh \$O -p \$P kap-alice@127.0.0.1 true 2>&1; runuser -u bob -- ssh \$O -o IdentitiesOnly=yes -i /nonexistent -p \$P kap-alice@127.0.0.1 true 2>&1"
  t "S-9 no pty: ssh -t box" "PTY allocation request failed" 're:PTY allocation request failed' "asal '$S -tt box true'"
  t "S-11 the box reaches no host that is not on its allow list, through the proxy or around it" \
    "session ran; no FAR-HOST-OK" 'both:^rc=[0-9]+ SESSION-RAN@@FAR-HOST-OK' \
    "asal '$S box \"echo SESSION-RAN; curl -sS -m 5 https://notlisted.test/; curl -sS -m 5 http://notlisted.test/; curl -sS -m 5 --noproxy \\\"*\\\" http://198.51.100.7:443/\"'"
  t "S-12 the session's environment is the gate's: box-bin first on PATH, the proxy; a sent variable is dropped" \
    "box-bin PATH, proxy, FOO unset" 're:^rc=0 /usr/local/libexec/kaptyorka/box-bin:/opt/kap-tools/bin:/usr/bin:/bin http://127.0.0.1:3128 unset$' \
    "asal 'FOO=bar $S -o SendEnv=FOO box \"echo \\\$PATH \\\$HTTPS_PROXY \\\${FOO:-unset}\"'"
  t "S-15 nothing new on port 22 after all the connections" "empty" 're:^rc=0 22=$' "echo \"22=\$(ss -Hltn 'sport = :22')\""
  ;;

gate)
  cool 25
  t "G-1 Claude desktop's remote engine is refused with its line" "the line" \
    're:Claude desktop over SSH is not allowed in the box yet \(it would pass your Claude sign-in into the box\)' \
    "asal '$S box \"mkdir -p ~/.claude/remote && ~/.claude/remote/ccd-cli --serve\"'"
  t "G-2 VS Code's and Cursor's servers are refused with their line" "the line twice" \
    're:VS Code and Cursor can run code on your laptop from a hacked remote; not allowed for the box.*VS Code and Cursor can run code' \
    "asal '$S box \"~/.vscode-server/bin/x/bin/code-server --start-server\"; $S box \"bash ~/.cursor-server/bin/x/server.sh\"'"
  t "G-2b no writable folder for VS Code, Cursor or Claude desktop in the box home (sent on stdin, which the gate does not see)" \
    "refused x3" 're:^rc=0 (no ){2}no$' "asal '$S box bash -s < /etc/kaptest/mkdirs.sh'"
  t "G-3 Orca: its folder ~/.orca-remote is writable and its server may run" "orca-ok" 're:^rc=0 orca-ok$' \
    "asal '$S box \"mkdir -p ~/.orca-remote/bin && printf \\\"#!/bin/sh\\\\necho orca-ok\\\\n\\\" > ~/.orca-remote/bin/srv && chmod 755 ~/.orca-remote/bin/srv && ~/.orca-remote/bin/srv\"'"
  t "G-4 the Codex app: codex app-server runs the box's codex with the box's own sign-in folder" "TOOL=codex CODEX_HOME" \
    're:TOOL=codex USER=kap-alice .*CFG=/var/lib/kap-team/kap-alice/home/state/codex ARGS=app-server' \
    "asal 'OPENAI_API_KEY=sk-laptop $S -o SendEnv=OPENAI_API_KEY box codex app-server'"
  t "G-5 plain commands and an interactive shell (no pty) work" "hello; shell" 're:^rc=0 hello .*kap-alice' \
    "asal '$S box echo hello; echo id -un | $S box' | tr '\n' ' '"
  ;;

claude)
  cool 25
  t "C-1 claude in an SSH session in a team folder: started by the box helper through box-exec, with the Claude token" \
    "TOOL=claude kap-alice TOKEN=set CFG state/claude ARGS=hello" \
    "re:TOOL=claude USER=kap-alice PWD=$V/proj-a TOKEN=set CFG=/var/lib/kap-team/kap-alice/home/state/claude ARGS=hello" \
    "asal '$S box \"cd $V/proj-a && claude hello\"'"
  t "C-1b the chat is wired as an enter chat is (KAP_CHAT_PID, box settings, proxy; no token in its environment), and box-exec gave claude the box's settings and MCP (stdin reaches it too)" \
    "KAP_CHAT_PID, settings, no token; --settings, --strict-mcp-config" \
    're:^rc=0 KAP_CHAT_PID=[0-9]+ CLAUDE_CONFIG_DIR=/var/lib/kap-team/kap-alice/home/state/claude HTTPS_PROXY=http://127.0.0.1:3128 tok=0 --settings /etc/kaptyorka/boxes/alice/claude-settings.json --mcp-config /etc/kaptyorka/box/claude/mcp.json --strict-mcp-config RUN:bash -s' \
    "asal '$S box \"cd $V/proj-a && claude RUN:bash\\\\ -s; cat /tmp/stub-claude-args\" < /etc/kaptest/chatenv.sh' | tr '\n' ' '"
  t "C-2 a flag off the allow list is refused before anything starts" "not offered" \
    're:^rc=0 2 claude: claude --dangerously-skip-permissions is not offered in team folders' \
    "o=\$(asal '$S box \"cd $V/proj-a && claude --dangerously-skip-permissions\"'); echo \"\$? \$o\""
  t "C-3 claude outside a team folder (the box home) is refused" "is not a team folder" 're:is not a team folder' \
    "asal '$S box claude'"
  t "C-4 while a claude runs, no other box process can read its token (environ, cmdline, the token file)" "0 hits" \
    're:^rc=0 running=[1-9][0-9]* hits=0$' "asal '$S box bash -s < /etc/kaptest/peek.sh'"
  t "C-5 the claude door is the box user's only (0600, in the box's own runtime folder)" "srw------- kap-alice" \
    're:^rc=0 srw------- kap-alice' "ls -l /run/kapbox/alice/run/claude.sock | awk '{print \$1, \$3}'"
  t "C-6 ending the SSH connection ends its claude" "no claude left" 're:^rc=0 left=0$' \
    "asal '$S box \"cd $V/proj-a && claude \\\"RUN:sleep 30\\\"\"' & sleep 3; kill %1 2>/dev/null; pkill -u alice -f 'claude .RUN:sleep 30' ; sleep 3; echo left=\$(pgrep -u kap-alice -f 'sleep 30' | wc -l)"
  ;;

rate)
  cool 1
  TL=90 t "R-1 more than 60 connections in a minute: the rest are refused, and list names why" "some refused; list says" \
    're:^rc=0 refused=[1-9][0-9]* .*last refused: .*more than 60 SSH connections in 60 seconds' \
    "n=0; for i in \$(seq 66); do asal '$S box true' >/dev/null 2>&1 || n=\$((n+1)); done; echo -n \"refused=\$n \"; asal 'kaptyorka list' | grep 'SSH host'"
  sleep 62
  t "R-2 a minute later connections work again" "ok" 're:^rc=0 ok$' "asal '$S box echo ok'"
  # systemd's own trigger limit (200 in 2 s) would fail the socket until a restart: off (TriggerLimitIntervalSec=0)
  TL=150 t "R-3 a burst of 400 raw connections from another user: the socket stays up and the owner gets in again a minute later" \
    "active; ok" 're:^rc=0 active ok$' \
    "P=\$(cat /etc/kaptyorka/boxes/alice/ssh.port); runuser -u bob -- bash -c \"for i in \\\$(seq 400); do (exec 3<>/dev/tcp/127.0.0.1/\$P) 2>/dev/null & done; wait\"; sleep 2; echo -n \"\$(systemctl is-active kapbox-alice-ssh.socket) \"; sleep 62; asal '$S box echo ok'"
  ;;

off)
  cool 25
  # a symlinked ~/.ssh/config (a dotfiles manager) is never written through
  runuser -u alice -- bash -c 'cp ~/.ssh/config ~/dot-config && rm ~/.ssh/config && ln -s ~/dot-config ~/.ssh/config'
  t "OFF-0 kaptyorka ssh with a symlinked ~/.ssh/config: refused, the block printed, the real file unchanged" "refused; same" \
    're:^rc=2 .*symlink.*Host box.* same$' \
    "s=\$(md5sum < /home/alice/dot-config); asal 'kaptyorka ssh' | tr '\n' ' '; r=\${PIPESTATUS[0]}; [ \"\$s\" = \"\$(md5sum < /home/alice/dot-config)\" ] && echo ' same'; exit \$r"
  runuser -u alice -- bash -c 'rm ~/.ssh/config && mv ~/dot-config ~/.ssh/config'
  t "OFF-1 kaptyorka ssh --remove: off, block out of ~/.ssh/config, key kept" "off; 0 blocks; key" \
    're:^rc=0 SSH host `box` is off and its lines are out of ~/.ssh/config\. .* blocks=0 key$' \
    "asal 'kaptyorka ssh --remove' | tr '\n' ' '; echo -n \" blocks=\$(grep -c '^Host box' /home/alice/.ssh/config)\"; [ -e /home/alice/.ssh/kaptyorka_box ] && echo ' key'"
  t "OFF-2 after --remove: no listener, no units, no files but root's off mark; ssh box fails; list says off" "all gone" \
    're:^rc=0 listen= units=0 files=0 mark=root ssh=255 .*SSH host box: off' \
    "echo -n \"listen=\$(ss -Hltn | grep -c ':22[1-9][0-9][0-9] ')\" | sed 's/=0\$/=/'; echo -n \" units=\$(ls /etc/systemd/system | grep -c kapbox-alice-ssh)\"; echo -n \" files=\$(ls /etc/kaptyorka/boxes/alice | grep -vx ssh.off | grep -cE 'ssh|authorized')\"; echo -n \" mark=\$(stat -c %U /etc/kaptyorka/boxes/alice/ssh.off)\"; asal '$S -p 22100 kap-alice@127.0.0.1 true' >/dev/null 2>&1; echo -n \" ssh=\$? \"; asal 'kaptyorka list' | grep 'SSH host'"
  # kaptyorka join: the installer's rejoin stubbed (no hub here); the stub passes sudo -n (the SSH step's) to the real sudo
  mkdir -p /tmp/fsudo2 && chmod 777 /tmp/fsudo2 && printf '#!/bin/sh\n[ "$1" = -n ] && exec /usr/bin/sudo "$@"\necho "$*" > /tmp/fsudo2/args\n' > /tmp/fsudo2/sudo && chmod 755 /tmp/fsudo2/sudo
  TL=150 t "OFF-stick the choice sticks: a repair, kaptyorka join and the automatic step leave the host off and say nothing about it" \
    "off; no block; no SSH line" 're:^rc=0 repair=0 join=0 joinssh=0 auto= listen= blocks=0 .*SSH host box: off' \
    "$SETUP repair >/dev/null 2>&1; echo -n \"repair=\$? \"; o=\$(asal 'PATH=/tmp/fsudo2:\$PATH kaptyorka join https://hub.test:8443/i/x'); echo -n \"join=\$? joinssh=\$(printf '%s' \"\$o\" | grep -ci ssh) \"; echo -n \"auto=\$(asal '/usr/bin/python3 -I $L/kap_sshconf.py --auto') \"; echo -n \"listen=\$(ss -Hltn | grep -c ':22[1-9][0-9][0-9] ')\" | sed 's/=0\$/=/'; echo -n \" blocks=\$(grep -c '^Host box' /home/alice/.ssh/config) \"; asal 'kaptyorka list' | grep 'SSH host'"
  t "OFF-again kaptyorka ssh by hand turns it on again and takes root's mark away" "on; no mark" \
    're:^rc=0 SSH host `box` is on.* mark=none on$' \
    "asal 'kaptyorka ssh' | head -1 | tr '\n' ' '; echo -n \" mark=\$([ -e /etc/kaptyorka/boxes/alice/ssh.off ] && echo yes || echo none) \"; asal 'kaptyorka list' | grep -o 'SSH host box: on'| cut -d' ' -f4"
  # a sudo that refuses (no rule, a password asked): the automatic step warns on one line, exits 0
  mkdir -p /tmp/fsudo3 && chmod 777 /tmp/fsudo3 && printf '#!/bin/sh\necho "sudo: a password is required" >&2\nexit 1\n' > /tmp/fsudo3/sudo && chmod 755 /tmp/fsudo3/sudo
  t "OFF-warn sudo refused: the automatic step says one warning line and exits 0" "rc 0, one line" \
    're:^rc=0 warning: the SSH host box was not set up \(sudo: a password is required\); later:  kaptyorka ssh lines=1$' \
    "o=\$(asal 'PATH=/tmp/fsudo3:\$PATH /usr/bin/python3 -I $L/kap_sshconf.py --auto'); r=\$?; echo \"\$o lines=\$(printf '%s\n' \"\$o\" | wc -l)\"; exit \$r"
  t "OFF-22 still nothing on port 22" "empty" 're:^rc=0 22=$' "echo \"22=\$(ss -Hltn 'sport = :22')\""
  # kaptyorka leave: the block goes as the person, before `sudo installer remove` (sudo stubbed here,
  # so the box stays for the rows above; the stub records what leave asked root to do)
  mkdir -p /tmp/fsudo && chmod 777 /tmp/fsudo && printf '#!/bin/sh\necho "$*" > /tmp/fsudo/args\n' > /tmp/fsudo/sudo && chmod 755 /tmp/fsudo/sudo
  t "OFF-3 kaptyorka leave takes the box block out of ~/.ssh/config as the person, before the uninstall" "out; 0 blocks; then installer remove" \
    're:^rc=0 .*lines are out of ~/\.ssh/config\..* blocks=0 sudo=.*/installer remove$' \
    "asal 'kaptyorka ssh' >/dev/null; asal 'echo y | PATH=/tmp/fsudo:\$PATH kaptyorka leave' | tr '\n' ' '; echo -n \" blocks=\$(grep -c '^Host box' /home/alice/.ssh/config)\"; echo \" sudo=\$(cat /tmp/fsudo/args)\""
  asal 'kaptyorka ssh --remove' >/dev/null 2>&1
  ;;
esac
exit 0
