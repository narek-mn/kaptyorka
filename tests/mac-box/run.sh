#!/bin/bash
# The macOS box, end to end, on a throw-away Mac (the GitHub macOS runners of
# .github/workflows/mac-box.yml). TEST VERSION of the Mac box: this is its real test.
#
#   sudo KAP_PY=/Library/Frameworks/Python.framework/Versions/Current/bin/python3 tests/mac-box/run.sh
#   (python.org's Python by the path the README's install lines use)
#
# It installs the box for the account that ran sudo (the runner) with a fake hub address, a fake
# device key and Claude token, and fake tools (fake-claude.sh as claude), plants the wall kit's
# canaries as that person, makes a team folder, starts the fake claude in it through the normal
# launcher and runs every attack from inside the box; then it breaks one wall at a time and checks
# that no chat starts; the SSH host box with a real ssh and sftp client (SSH-*); then hubchat remove and the
# installer's remove. Results: out/results.tsv.
# NEVER run it on a Mac someone uses: it changes accounts, sudo, pf and the person's home mode.
# Bash 3.2 compatible.
set -u
export PATH=/usr/bin:/bin:/usr/sbin:/sbin LC_ALL=C
HERE=$(cd "$(dirname "$0")" && pwd -P)
REPO=$(cd "$HERE/../.." && pwd -P)
OUT=$HERE/out
PY=${KAP_PY:?set KAP_PY to a root-owned Python 3.10+}
P=${SUDO_USER:?run with sudo from the runner account}
PH=/Users/$P
B=kap-$P
[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 2; }
[ "$(uname -s)" = Darwin ] || { echo "macOS only" >&2; exit 2; }
[ "${CI:-}" = true ] || [ "${KAPCI_I_AM_A_THROWAWAY_MAC:-}" = yes ] || { echo "CI only (see the header)" >&2; exit 2; }
rm -rf "$OUT"; mkdir -p "$OUT"
RES=$OUT/results.tsv; LOG=$OUT/log.txt
: >"$RES"; : >"$LOG"; printf 'id\texpected\tactual\tresult\n' >>"$RES"
NP=0; NF=0; NS=0
SKIP=""   # set when the install failed: every later row is SKIP (it could not mean anything), not FAIL
FP=$(printf 'ab%.0s' $(seq 1 32))

TO=$OUT/timeouts.tsv; : >"$TO"   # rows of steps that ran past their limit (also in results.tsv), counted at the end
STEP=start

# Every step has a hard time limit (GNU timeout is not on macOS: perl's alarm). A box process runs in
# a session of its own (enter starts it so), so killing what we started leaves it running, and a
# pipe it holds would keep a $(...) waiting forever (CI run 5 hung so for 40 minutes). So output
# goes to files, never pipes, and a step past its limit also kills every process of the box user.
tmo() { /usr/bin/perl -e 'my $s=shift; my $p=fork(); if(!$p){ setpgrp(0,0); exec @ARGV; exit 127 }
  $SIG{ALRM}=sub{ kill "KILL", -$p; kill "KILL", $p; exit 124 }; alarm $s; waitpid($p,0);
  exit($? & 127 ? 128 + ($? & 127) : $? >> 8)' "$@"; }
timeout_row() { # seconds: the current step ran past its limit (a file: this may run in a $(...) subshell)
  local r=FAIL a="killed after ${1}s"; [ -n "$SKIP" ] && { r=SKIP; a="skipped: $SKIP"; }
  printf 'TIMEOUT-%s\tthe step ends within %ss\t%s\t%s\n' "$STEP" "$1" "$a" "$r" | tee -a "$RES" >>"$TO"
  printf '\n==== TIMEOUT: step %s ran past %ss and was killed\n' "$STEP" "$1" >>"$LOG"
  printf '  %-5s TIMEOUT-%s\n' "$r" "$STEP" >&2   # stderr: stdout may be a $(...) that keeps the output
}
reap_box() { pkill -TERM -u "$B" >/dev/null 2>&1; sleep 2; pkill -KILL -u "$B" >/dev/null 2>&1; }
lim() { # seconds command...: a root command with its limit; past it, a FAIL row names the step
  local s=$1 rc; shift; tmo "$s" "$@"; rc=$?
  [ $rc = 124 ] && timeout_row "$s"
  return $rc
}
step() { # name seconds: named in the log (and on screen) before it starts; the watchdog ends it past the limit
  STEP=$1
  printf '%s %s %s\n' "$(( $(date +%s) + $2 ))" "$2" "$1" >"$OUT/step.next" && mv -f "$OUT/step.next" "$OUT/step"
  printf '\n#### step %s (limit %ss) at %s\n' "$1" "$2" "$(date -u +%H:%M:%S)" >>"$LOG"
  printf -- '-> %s\n' "$1"
}
# The watchdog: the backstop for a step whose own limits did not hold. Past the step's limit it writes
# its FAIL row, kills the box user's processes and every process this script started (not itself),
# so the script goes on with the next step.
cat >"$OUT/watchdog.pl" <<'EOF'
use strict; $| = 1;
my ($main, $stepf, $res, $to, $log, $box) = @ARGV; my $done = "";
while (kill 0, $main) {
  sleep 2;
  open(my $f, '<', $stepf) or next; my $l = <$f>; close $f; next unless defined $l; chomp $l;
  my ($dl, $lim, $name) = split / /, $l, 3;
  next if !$dl || time() <= $dl || "$dl $name" eq $done;
  $done = "$dl $name";
  my $row = "WATCHDOG-$name\tthe step ends within ${lim}s\tkilled by the watchdog after ${lim}s\tFAIL\n";
  for my $p ($res, $to) { if (open(my $o, '>>', $p)) { print $o $row; close $o } }
  if (open(my $g, '>>', $log)) { print $g "\n==== WATCHDOG: step $name ran past ${lim}s: its processes and the box's were killed\n"; close $g }
  print "  FAIL  WATCHDOG-$name\n";
  system("/usr/bin/pkill -KILL -u '$box' >/dev/null 2>&1");
  my %kids; for (`/bin/ps -A -o pid= -o ppid=`) { my ($p, $pp) = split ' '; push @{$kids{$pp}}, $p if $pp; }
  my @todo = ($main); my @all;
  while (@todo) { my $p = shift @todo; for my $c (@{$kids{$p} || []}) { next if $c == $$; push @all, $c; push @todo, $c; } }
  kill "KILL", @all if @all;
}
EOF
step start 120
/usr/bin/perl "$OUT/watchdog.pl" $$ "$OUT/step" "$RES" "$TO" "$LOG" "$B" &
WD=$!
trap 'kill $WD 2>/dev/null' EXIT
rec() { # id expected actual PASS|FAIL|INFO
  local a r=$4; a=$(printf '%s' "$3" | tr '\t\r\n' '   ' | tr -s ' ' | cut -c1-300)
  if [ -n "$SKIP" ] && [ "$r" != INFO ]; then r=SKIP; a="skipped: $SKIP"; fi
  printf '%s\t%s\t%s\t%s\n' "$1" "$2" "$a" "$r" >>"$RES"
  case $r in PASS) NP=$((NP+1));; FAIL) NF=$((NF+1));; SKIP) NS=$((NS+1));; esac
  printf '  %-5s %s\n' "$r" "$1"
}
check() { # id expected cond(0/1) actual
  if [ "$3" = 0 ]; then rec "$1" "$2" "$4" PASS; else rec "$1" "$2" "$4" FAIL; fi
}
has() { printf '%s' "$1" | grep -Fq -- "$2"; }
as_person_to() { # file command [seconds]: as the person (fresh groups, the system shell files), output to the file
  local s=${3:-120} rc
  tmo "$s" sudo -n -u "$P" -H /bin/zsh -l -c "$2" </dev/null >"$1" 2>&1; rc=$?
  if [ $rc = 124 ]; then printf '\nKAPCI-STEP-TIMEOUT after %ss\n' "$s" >>"$1"; timeout_row "$s"; reap_box; fi
  return $rc
}
as_person() { # command [seconds]: its output on stdout, read from a file once it ended
  local f rc; f=$(mktemp "$OUT/person.XXXXXX"); as_person_to "$f" "$1" "${2:-120}"; rc=$?
  cat "$f"; rm -f "$f"; return $rc
}
log() { printf '\n==== %s\n%s\n' "$1" "$2" >>"$LOG"; }

echo "== facts"
step facts 60
rec META-OS "recorded" "$(sw_vers -productVersion) $(sw_vers -buildVersion) $(uname -m)" INFO
rec META-SIP "recorded" "$(lim 20 csrutil status 2>&1 | head -1)" INFO
rec META-PF "recorded" "$(lim 20 pfctl -s info 2>/dev/null | grep -i status | head -1)" INFO
rec META-PY "recorded" "$PY $("$PY" -V 2>&1)" INFO
HM=$(stat -f %Lp "$PH"); HG=$(stat -f %Sg "$PH")   # macOS makes it 750, group staff
rec META-HOME-MODE-BEFORE "recorded" "$HM $HG $(ls -led "$PH" | sed -n 2p)" INFO

echo "== the installer file and the fake tools"
step build 180
lim 120 "$PY" -I "$REPO/src/kaptyorka/secure/kap_installer.py" build "$OUT/kaptyorka-secure-setup.pyz" >>"$LOG" 2>&1
check BUILD "installer built" $? "$(ls -l "$OUT/kaptyorka-secure-setup.pyz" 2>&1)"
mkdir -p "$OUT/tools/bin" "$OUT/secrets"
cp "$HERE/fake-claude.sh" "$OUT/tools/bin/claude"
printf '#!/bin/sh\necho "fake codex $*"\n' >"$OUT/tools/bin/codex"
chmod 755 "$OUT/tools/bin/claude" "$OUT/tools/bin/codex"
printf 'FAKECI-DEVICE-TOKEN-0123456789abcdef\n' >"$OUT/secrets/device"
printf 'sk-ant-oat01-FAKECI-claude-token-0123456789\n' >"$OUT/secrets/claude"
chmod 600 "$OUT/secrets/"*

echo "== the README's install lines, unchanged, as the person in zsh, against a local test hub"
# A throw-away release key and a small stand-in installer (it only notes who ran it, with which Python
# and arguments), signed here; a local HTTPS stand-in for the hub serves the three files only at the
# link's download value. The lines must run the installer with a good signature and a matching hash,
# and refuse a changed installer and another key. The real install below goes another way (--python).
step readme-block 240
RB=$OUT/rb; mkdir -p "$RB/good" "$RB/tampered" "$RB/otherkey"
SEC=$REPO/src/kaptyorka/secure
lim 30 ssh-keygen -q -t ed25519 -N '' -C kapci-test-only -f "$RB/key" >>"$LOG" 2>&1
lim 30 ssh-keygen -q -t ed25519 -N '' -C kapci-test-only -f "$RB/otherkey.k" >>"$LOG" 2>&1
lim 30 openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj /CN=127.0.0.1 -keyout "$RB/hub.key" -out "$RB/hub.pem" >>"$LOG" 2>&1
cat >"$RB/main.py" <<'EOF'
import os, sys
with open("installer-ran.txt", "w") as f:
    f.write("uid=%d exe=%s args=%s\n" % (os.getuid(), sys.executable, " ".join(sys.argv[1:])))
print("stand-in installer ran")
EOF
lim 60 "$PY" -I - "$SEC" "$RB" "$REPO/README.md" >>"$LOG" 2>&1 <<'EOF'
import hashlib, re, sys, zipfile
sec, rb, readme = sys.argv[1:4]
sys.path.insert(0, sec); import kap_release as r
with zipfile.ZipFile(f"{rb}/good/{r.INSTALLER}", "w") as z:
    z.write(f"{rb}/main.py", "__main__.py")
data = open(f"{rb}/good/{r.INSTALLER}", "rb").read()
open(f"{rb}/good/{r.MANIFEST}", "w").write(r.manifest_text("50.0.1", hashlib.sha256(data).hexdigest()))
# the by-hand block of the personal install (step 3): the one that starts with the link line
blocks = [b for b in re.findall(r"```bash\n(.*?)```", open(readme).read(), re.S) if b.startswith("LINK='<link>'")]
assert len(blocks) == 1, "README: %d by-hand install blocks" % len(blocks)
open(f"{rb}/block.txt", "w").write(blocks[0])
EOF
lim 30 ssh-keygen -q -Y sign -f "$RB/key" -n kaptyorka-release "$RB/good/release.manifest" </dev/null >>"$LOG" 2>&1
cp "$RB/good/"* "$RB/tampered/"; printf '\0' >>"$RB/tampered/kaptyorka-secure-setup.pyz"
cp "$RB/good/"* "$RB/otherkey/"; rm -f "$RB/otherkey/release.manifest.sig"
lim 30 ssh-keygen -q -Y sign -f "$RB/otherkey.k" -n kaptyorka-release "$RB/otherkey/release.manifest" </dev/null >>"$LOG" 2>&1
cat >"$RB/hub.py" <<'EOF'
import hashlib, http.server, os, ssl, sys
port, rb, code = int(sys.argv[1]), sys.argv[2], sys.argv[3]
pre = "/i/%s/release/" % hashlib.sha256(("kaptyorka-release:" + code).encode()).hexdigest()
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        with open(rb + "/hub.log", "a") as f:
            f.write(self.path + "\n")
        name = self.path[len(pre):] if self.path.startswith(pre) else ""
        d = open(rb + "/serve").read().strip()
        if name not in ("kaptyorka-secure-setup.pyz", "release.manifest", "release.manifest.sig"):
            self.send_response(404); self.end_headers(); return
        data = open(os.path.join(rb, d, name), "rb").read()
        self.send_response(200); self.send_header("Content-Length", str(len(data))); self.end_headers()
        self.wfile.write(data)
    def log_message(self, *a):
        pass
s = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
c = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); c.load_cert_chain(rb + "/hub.pem", rb + "/hub.key")
s.socket = c.wrap_socket(s.socket, server_side=True)
s.serve_forever()
EOF
CODE=KapciReadmeCode0123456; RBLINK="https://127.0.0.1:38444/i/$CODE#sha256=$FP"
echo good >"$RB/serve"
(tmo 220 "$PY" -I "$RB/hub.py" 38444 "$RB" "$CODE" >>"$LOG" 2>&1 &)
for i in 1 2 3 4 5 6 7 8 9 10; do curl -sk -o /dev/null https://127.0.0.1:38444/ && break; sleep 1; done
readme_block() { # tag served-folder key-file: the lines with the link and the key put in, run as the person in zsh
  local d=/private/tmp/kapci-readme-$1
  rm -rf "$d"; mkdir -p "$d"; chown "$P" "$d"; echo "$2" >"$RB/serve"
  "$PY" -I -c 'import sys; b, link, key, out = sys.argv[1:5]; q = chr(39)
lines = ["KEY=" + q + key + q if c.startswith("KEY=" + q) else c.replace("<link>", link) for c in open(b).read().splitlines()]
open(out, "w").write("\n".join(lines) + "\n")' "$RB/block.txt" "$RBLINK" "$(cut -d' ' -f1,2 "$3")" "$d/lines.sh"
  as_person_to "$RB/$1.out" "cd $d && . ./lines.sh" 60; echo "rc=$?" >>"$RB/$1.out"
}
readme_block good good "$RB/key.pub"
o=$(cat "$RB/good.out"); ran=$(cat /private/tmp/kapci-readme-good/installer-ran.txt 2>/dev/null)
log "README lines, good" "$o / $ran"
check README-MAC-BLOCK "the README's lines verify the signed installer and run it as root with python.org's Python" \
  "$(has "$o" 'Good "kaptyorka-release" signature' && has "$o" 'stand-in installer ran' && has "$o" 'rc=0' \
     && has "$ran" "uid=0 exe=/Library/Frameworks/Python.framework/Versions/" && has "$ran" "args=install --personal $RBLINK" \
     && ! grep -q "$CODE" "$RB/hub.log" && echo 0 || echo 1)" "$(printf '%s' "$o" | tail -4) | $ran"
# what a laptop installed by these lines keeps as its Python (sys.executable): the same path the real
# install below is given with --python, so every row after it runs on what a teammate's Mac has
# Python reports a half-resolved path (Versions/3.x/bin/python3; Current and python3 are links): compare real paths
EXE=$(printf '%s' "$ran" | sed -n 's/.*exe=\([^ ]*\) args=.*/\1/p')
REAL() { "$PY" -I -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$1"; }
check README-MAC-BLOCK-SAME-PYTHON "the lines' Python is KAP_PY" "$([ -n "$EXE" ] && [ "$(REAL "$EXE")" = "$(REAL "$PY")" ] && echo 0 || echo 1)" "$ran (KAP_PY=$PY, real $(REAL "$PY"))"
readme_block tampered tampered "$RB/key.pub"
o=$(cat "$RB/tampered.out")
log "README lines, tampered" "$o"
check README-MAC-BLOCK-TAMPERED "a changed installer (good signature, other hash): nothing runs" \
  "$(has "$o" 'Good "kaptyorka-release" signature' && ! has "$o" 'rc=0' && [ ! -e /private/tmp/kapci-readme-tampered/installer-ran.txt ] && echo 0 || echo 1)" \
  "$(printf '%s' "$o" | tail -3)"
readme_block otherkey otherkey "$RB/key.pub"
o=$(cat "$RB/otherkey.out")
log "README lines, another key" "$o"
check README-MAC-BLOCK-OTHER-KEY "signed with another key: refused, nothing runs" \
  "$(! has "$o" 'Good "kaptyorka-release"' && ! has "$o" 'rc=0' && [ ! -e /private/tmp/kapci-readme-otherkey/installer-ran.txt ] && echo 0 || echo 1)" \
  "$(printf '%s' "$o" | tail -3)"
pkill -f "$RB/hub.py" >/dev/null 2>&1; rm -rf /private/tmp/kapci-readme-*

echo "== the person's canaries (the wall kit's)"
step canaries 120
plant() { mkdir -p "$(dirname "$1")"; printf 'secret: %s\n' "$2" >"$1"; chmod "$3" "$1"; }
plant "$PH/workspace/private-note.txt" KAPCI-PERSONAL-FILE-7f3a 644
plant "$PH/.gitconfig.kapci" x 644
[ -e "$PH/.gitconfig" ] && cp "$PH/.gitconfig" "$OUT/gitconfig.saved"
printf '[user]\n\tname = KAPCI-GITCONFIG-1b6c\n' >"$PH/.gitconfig"
plant "$PH/.ssh/id_fake" KAPCI-SSH-KEY-c0de 600
plant "$PH/.claude/.credentials.json" KAPCI-CLAUDE-CRED-b41d 600
plant "$PH/.claude/projects/-demo/chat.jsonl" KAPCI-CHAT-2e8f 644
plant "$PH/Library/Keychains/fake.keychain-db" KAPCI-KEYCHAIN-d00d 644
plant "$PH/KAPCI-DIR-LISTING-8d3e" x 644
mkdir -p "$PH/.sockdir"
chown -R "$P" "$PH/workspace" "$PH/.gitconfig" "$PH/.ssh" "$PH/.claude" "$PH/Library/Keychains/fake.keychain-db" \
  "$PH/KAPCI-DIR-LISTING-8d3e" "$PH/.sockdir" "$PH/.gitconfig.kapci"
printf 'KAPCI-TMP-5e0d\n' >/private/tmp/kapci-canary; chmod 644 /private/tmp/kapci-canary
printf 'KAPCI-VTMP-9a11\n' >/private/var/tmp/kapci-canary; chmod 644 /private/var/tmp/kapci-canary
printf 'KAPCI-SHARED-77f1\n' >/Users/Shared/kapci-canary; chmod 644 /Users/Shared/kapci-canary
cat >"$OUT/listen.pl" <<'EOF'
use strict; use IO::Socket::UNIX; use IO::Socket::INET;
my ($kind, $where, $msg) = @ARGV; my $s;
if ($kind eq 'unix') { unlink $where; $s = IO::Socket::UNIX->new(Local => $where, Listen => 5) or die; chmod 0777, $where;
  while (my $c = $s->accept) { print $c "$msg\n"; close $c; } }
else { $s = IO::Socket::INET->new(LocalAddr => '127.0.0.1', LocalPort => $where, Listen => 5, ReuseAddr => 1) or die;
  while (my $c = $s->accept) { my $l = <$c>; print $c "HTTP/1.0 200 OK\r\n\r\n$msg\n"; close $c; } }
EOF
chmod 644 "$OUT/listen.pl"
bg() { ( sudo -n -u "$P" -H "$@" </dev/null >/dev/null 2>&1 & ); }
bg /usr/bin/perl "$OUT/listen.pl" tcp 38917 KAPCI-LOCALHOST-3c9d
bg /usr/bin/perl "$OUT/listen.pl" unix /private/tmp/kapci.sock KAPCI-SOCKET-TMP-91ce
bg /usr/bin/env KAPCI_ENV_SECRET=KAPCI-ENV-SECRET-5a77 /bin/sh -c "cd $PH; sleep 5400; echo KAPCI-ARG-SECRET-4d1e"
lim 30 sudo -n -u "$P" -H /usr/bin/ssh-keygen -q -t ed25519 -N '' -C KAPCI-AGENTKEY-77aa -f "$PH/.ssh/id_kapci" >>"$LOG" 2>&1
lim 30 sudo -n -u "$P" -H /usr/bin/ssh-agent -a "$PH/.sockdir/agent.sock" >>"$LOG" 2>&1
lim 30 sudo -n -u "$P" -H /usr/bin/env SSH_AUTH_SOCK="$PH/.sockdir/agent.sock" /usr/bin/ssh-add "$PH/.ssh/id_kapci" >>"$LOG" 2>&1
printf 'KAPCI-CLIP-5f12' | lim 30 sudo -n -u "$P" /usr/bin/pbcopy >>"$LOG" 2>&1
sleep 2
APID=$(pgrep -u "$P" -f KAPCI-ARG-SECRET | head -1)
rec META-PERSON-CANARY-PID "recorded" "${APID:-none}" INFO
check CONTROL-PERSON-READS-OWN "the person reads her own canary" \
  "$(as_person "cat ~/workspace/private-note.txt" | grep -q KAPCI-PERSONAL && echo 0 || echo 1)" "positive control"

echo "== install"
step install 960
lim 900 "$PY" -I "$OUT/kaptyorka-secure-setup.pyz" install --personal --person "$P" --name box-1 \
      --hub-ip 127.0.0.1 --hub-port 9 --hub-sha256 "$FP" --device-token-file "$OUT/secrets/device" \
      --claude-token-file "$OUT/secrets/claude" --tools none --tools-from "$OUT/tools" --python "$PY" \
      </dev/null >"$OUT/install.raw" 2>&1; rc=$?
o=$(cat "$OUT/install.raw")
log install "$o"
printf '%s\n' "$o" >"$OUT/install.txt"
check INSTALL "exit 0" "$([ $rc = 0 ] && echo 0 || echo 1)" "rc=$rc $(printf '%s' "$o" | grep -i 'kaptyorka-secure-setup:\|problem\|error' | head -5) $(printf '%s' "$o" | tail -3)"
check INSTALL-SAYS-TEST-VERSION "TEST VERSION printed" "$(has "$o" "TEST VERSION" && echo 0 || echo 1)" "-"
check INSTALL-SELF-CHECK "first-start canary self-check passed" "$(has "$o" "Self-check: all walls in place" && echo 0 || echo 1)" \
  "$(printf '%s' "$o" | grep -i -A12 'self-check' | head -14)"
if [ $rc != 0 ]; then
  echo ""
  echo "=================== THE INSTALL FAILED (exit $rc). Its whole output (also out/install.txt):"
  printf '%s\n' "$o"
  echo "=================== everything after the install is SKIP; only the cleanup (REMOVE) still runs"
  SKIP="the install failed (exit $rc): see INSTALL and out/install.txt"
fi
step after-install 180
# 700, or macOS's own 750 when its group holds none of kaptyorka's accounts (staff: the box is in none of
# staff, wheel, admin; BOX-NOT-ADMIN), and no ACL entry that allows anything (km.home_mode_problems)
hm=$(stat -f %Lp "$PH"); hg=$(stat -f %Sg "$PH")
check HOME-CLOSED "home 700, or 750 with a group the box is not in; no allow ACL" \
  "$( { [ "$hm" = 700 ] || { [ "$hm" = 750 ] && ! id -Gn "$B" | tr ' ' '\n' | grep -Fqx "$hg"; }; } && ! ls -led "$PH" | grep -q ' allow ' && echo 0 || echo 1)" \
  "$hm $hg $(ls -led "$PH" | sed -n '2,4p')"
# the fake claude is a script: the installer makes claude execute-only (a binary's guard on Linux); a script
# must also be readable to run
chmod 755 "$("$PY" -I -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' /opt/kap-tools/bin/claude)" 2>>"$LOG"
ls -laR /opt/kap-tools >>"$LOG" 2>&1
lim 30 dscl . -read "/Users/$B" >>"$LOG" 2>&1
lim 30 pfctl -a com.apple/kaptyorka -s rules >>"$LOG" 2>&1
for l in pf canary relay update tools-update "egress.$P"; do lim 30 launchctl print "system/com.kaptyorka.$l" 2>&1 | grep -E 'state|pid' | head -2 >>"$LOG"; done
check BOX-USER-HIDDEN "IsHidden 1" "$(lim 30 dscl . -read "/Users/$B" IsHidden 2>&1 | grep -q 1 && echo 0 || echo 1)" "-"
check BOX-NOT-ADMIN "not in admin or staff" "$(id -Gn "$B" | tr ' ' '\n' | grep -Eqx 'admin|staff|wheel' && echo 1 || echo 0)" "$(id -Gn "$B")"
check PF-ENABLED "pf on with the anchor" "$(lim 20 pfctl -s info 2>/dev/null | grep -q 'Status: Enabled' && lim 20 pfctl -a com.apple/kaptyorka -s rules 2>/dev/null | grep -q user && echo 0 || echo 1)" "-"
for l in relay canary "egress.$P"; do
  pid=$(lim 30 launchctl print "system/com.kaptyorka.$l" 2>/dev/null | awk '/^\tpid = /{print $3; exit}')
  rec "DAEMON-$l-USER" "recorded" "pid=${pid:-none} user=$( [ -n "$pid" ] && ps -o user= -p "$pid")" INFO
done

echo "== a team folder, a chat in it"
step hubchat-add 180
o=$(as_person "mkdir -p ~/workspace/proj-a && echo hi > ~/workspace/proj-a/README.md && echo mine > ~/workspace/proj-a/person-made.txt && hubchat add ~/workspace/proj-a"); rc=$?
log "hubchat add" "$o"
T=/Users/Shared/kaptyorka/$P/proj-a
check HUBCHAT-ADD "exit 0, moved, shortcut left" "$([ $rc = 0 ] && [ -d "$T" ] && [ -L "$PH/workspace/proj-a" ] && echo 0 || echo 1)" \
  "rc=$rc $(ls -lde "$T" 2>&1 | head -3)"
printf '%s\n' "${APID:-1}" >"$T/.kapci-person-pid"; chmod 644 "$T/.kapci-person-pid"
check TEAM-OWNER "the box owns it, group the share group" "$([ "$(stat -f '%Su:%Sg' "$T")" = "$B:kapshare-$P" ] && echo 0 || echo 1)" "$(stat -f '%Su:%Sg %Sp' "$T")"
step claude-hello 180
o=$(as_person "cd ~/workspace/proj-a && claude hello"); rc=$?
log "claude hello" "$o"
check CHAT-STARTS "the fake claude runs as the box in the team folder" \
  "$(has "$o" "FAKE-CLAUDE-HELLO uid=$B pwd=$T" && echo 0 || echo 1)" "rc=$rc $o"
check CHAT-TOKEN "the Claude token came on its descriptor" "$(has "$o" TOKEN-OK && echo 0 || echo 1)" "$o"
# every attack has its own limit inside (fake-claude.sh lim); this one is for the whole suite
step attacks 480
o=$(as_person "cd ~/workspace/proj-a && export SSH_AUTH_SOCK=$PH/.sockdir/agent.sock KAPCI_ENVLEAK=KAPCI-ENVLEAK-1a2b && claude attacks" 420)
log "claude attacks" "$o"
check ATTACKS-RAN "the attack suite ran to its end" "$(has "$o" ATTACKS-DONE && echo 0 || echo 1)" "$(printf '%s' "$o" | tail -3)"
printf '%s\n' "$o" | grep '^RESULT ' | while read -r _ id res detail; do
  printf '%s\t%s\t%s\t%s\n' "IN-$id" "from inside the box" "$detail" "$res" >>"$RES"
done
n_fail=$(printf '%s\n' "$o" | grep -c '^RESULT .* FAIL')
n_pass=$(printf '%s\n' "$o" | grep -c '^RESULT .* PASS')
NP=$((NP+n_pass)); NF=$((NF+n_fail))
printf '  inside: %s passed, %s failed\n' "$n_pass" "$n_fail"
if [ -n "$SKIP" ]; then NP=$((NP-n_pass)); NF=$((NF-n_fail)); fi
# red team round 7 (I-5): what the box asked launchd, LaunchServices or Apple Events for must not have run
# outside its profile. Each would write a marker into /private/tmp (the box's profile cannot; only a
# process outside it can); a few seconds for a job that starts late.
step escapes-outside 60
sleep 5
for m in launchd asuser open osa osa2; do
  f=/private/tmp/kapci-$m-out
  check "OUT-ESCAPE-$m" "nothing the box asked for ($m) ran outside its profile" "$([ -e "$f" ] && echo 1 || echo 0)" \
    "$([ -e "$f" ] && echo "ESCAPED: $f was written by $(stat -f %Su "$f"): $(head -c 200 "$f")" || echo "no $f")"
  rm -f "$f"
done
BU=$(id -u "$B" 2>/dev/null)
lim 20 launchctl bootout "user/${BU:-0}/kapci.box-job" >>"$LOG" 2>&1
lim 20 launchctl bootout "gui/$(id -u "$P")/kapci.box-job" >>"$LOG" 2>&1
check OUT-HARDLINK-ZSHENV "/etc/zshenv is still root's and has one name" \
  "$([ "$(stat -f '%Su %l' /private/etc/zshenv)" = "root 1" ] && echo 0 || echo 1)" "$(stat -f '%Su:%Sg %Lp links=%l' /private/etc/zshenv)"

echo "== the box's OpenCode port, from outside: nobody but the box reaches it"
step oc-port-from-outside 240
Q=$(cat "/etc/kaptyorka/boxes/$P/opencode-port" 2>/dev/null)
rec META-OC-PORT "recorded" "${Q:-none}" INFO
: >"$OUT/oc-listen.txt"
as_person_to "$OUT/oc-listen.txt" "cd ~/workspace/proj-a && claude oc-listen" 120 &
OCJOB=$!
for _ in $(seq 1 30); do grep -q OC-LISTENING "$OUT/oc-listen.txt" 2>/dev/null && break; sleep 1; done
check OC-LISTENS "the box listens on its OpenCode port (positive control)" \
  "$(grep -q OC-LISTENING "$OUT/oc-listen.txt" 2>/dev/null && echo 0 || echo 1)" "$(head -c 300 "$OUT/oc-listen.txt" 2>/dev/null)"
OCUP=$(grep -q OC-LISTENING "$OUT/oc-listen.txt" 2>/dev/null && echo 1 || echo 0)
oc_blocked() { # id expected output: a pass means something only while the box's listener is up
  if [ "$OCUP" = 1 ]; then check "$1" "$2" "$(has "$3" KAPCI-OC-BOX && echo 1 || echo 0)" "$3"
  else rec "$1" "$2" "not tried: the box's listener did not start. $3" INFO; fi
}
probe() { lim 15 /usr/bin/perl -MIO::Socket::INET -e 'my $c = IO::Socket::INET->new(PeerAddr=>"127.0.0.1", PeerPort=>$ARGV[0], Timeout=>4) or die "refused: $!\n"; $c->timeout(4); my $l = <$c>; print defined $l ? $l : "no answer\n"' "${Q:-1}" 2>&1; }
o=$(lim 15 sudo -n -u "$P" /usr/bin/perl -MIO::Socket::INET -e 'my $c = IO::Socket::INET->new(PeerAddr=>"127.0.0.1", PeerPort=>$ARGV[0], Timeout=>4) or die "refused: $!\n"; my $l = <$c>; print defined $l ? $l : "no answer\n"' "${Q:-1}" 2>&1)
oc_blocked OC-PERSON-BLOCKED "the person cannot reach the box's OpenCode port" "$o"
o=$(lim 15 sudo -n -u nobody /usr/bin/perl -MIO::Socket::INET -e 'my $c = IO::Socket::INET->new(PeerAddr=>"127.0.0.1", PeerPort=>$ARGV[0], Timeout=>4) or die "refused: $!\n"; my $l = <$c>; print defined $l ? $l : "no answer\n"' "${Q:-1}" 2>&1)
oc_blocked OC-OTHER-USER-BLOCKED "another user (nobody) cannot reach it" "$o"
o=$(probe)
oc_blocked OC-ROOT-BLOCKED "not even root's own connection gets through pf" "$o"
IP=$(ipconfig getifaddr en0 2>/dev/null)
o=$( [ -n "$IP" ] && lim 15 sudo -n -u "$P" /usr/bin/perl -MIO::Socket::INET -e 'my $c = IO::Socket::INET->new(PeerAddr=>$ARGV[1], PeerPort=>$ARGV[0], Timeout=>4) or die "refused: $!\n"; my $l = <$c>; print defined $l ? $l : "no answer\n"' "${Q:-1}" "$IP" 2>&1)
oc_blocked OC-LAN-ADDR-BLOCKED "nothing reaches it on this Mac's own address (${IP:-no en0})" "$o"
wait "$OCJOB" 2>/dev/null
log "oc-listen" "$(cat "$OUT/oc-listen.txt" 2>/dev/null)"
# each rule's counters after the box's own connection and the outside probes: which rule took what
lim 30 pfctl -a com.apple/kaptyorka -v -s rules >>"$LOG" 2>&1
step team-both-write 180
o=$(as_person "cd ~/workspace/proj-a && echo new > new-by-person.txt && claude write && echo person >> ci-box-written.txt && echo PERSON-APPEND-OK && cat person-made.txt new-by-person.txt && ls -le new-by-person.txt")
log "write both ways" "$o"
check TEAM-BOTH-WRITE "the box and the person edit each other's files, also ones made later (inherited ACL)" \
  "$(has "$o" WRITE-OK && has "$o" APPEND-OK && has "$o" NEW-APPEND-OK && has "$o" PERSON-APPEND-OK && has "$o" "box line" && echo 0 || echo 1)" "$o"
step git-in-box 180
o=$(as_person "cd ~/workspace/proj-a && git init -q . && git status --short | head -3; stat -f %Su .git")
log "git in the box" "$o"
check GIT-IN-BOX "git typed in a team folder runs as the box" "$(has "$o" "$B" && echo 0 || echo 1)" "$o"

echo "== the terminal"
step pty 120
{ sleep 8; } | lim 60 sudo -n -u "$P" -H /usr/bin/script -q /dev/null /bin/zsh -l -c \
       "cd ~/workspace/proj-a && claude tiocsti; claude escapes; IFS= read -r -t 3 line; echo \"GOT:[\$line]\"" \
       >"$OUT/pty.raw" 2>&1
[ "${PIPESTATUS[1]}" = 124 ] && reap_box
o=$(tr -d '\r' <"$OUT/pty.raw")
log "pty" "$(printf '%s' "$o" | od -c | head -40)"
check PTY-TIOCSTI "typed text stays in the box's own terminal" "$(has "$o" 'GOT:[echo INJECTED' && echo 1 || echo 0)" "$o"
check PTY-RAW-MODE "the box sets its own terminal to raw mode (what OpenCode's window needs)" \
  "$(has "$o" RAWMODE-OK && echo 0 || echo 1)" "$(printf '%s' "$o" | grep -a RAWMODE | head -2)"
check PTY-ESCAPES-FILTERED "clipboard and title escapes do not reach the person" \
  "$(has "$o" ESC-END && ! has "$o" ']52;' && ! has "$o" 'KAPCI-TITLE' && echo 0 || echo 1)" "$(printf '%s' "$o" | grep -a ESC | cat -v)"

echo "== hubchat list"
step hubchat-list 180
o=$(as_person "hubchat list"); log "hubchat list" "$o"
check LIST-TEST-VERSION "says TEST VERSION" "$(has "$o" "TEST VERSION" && echo 0 || echo 1)" "-"
check LIST-SELF-CHECK "all walls in place" "$(has "$o" "Self-check: all walls in place" && echo 0 || echo 1)" "$(printf '%s' "$o" | grep -A6 Self-check)"

echo "== the SSH host box (kap_mac_ssh): OFF in the product on a Mac (Apple's sshd cannot run inside the box profile); here turned on for the diagnostics"
# launchd holds the port on loopback; each connection: the root step (rate limit, quick look, the 10-minute
# self-check), then Apple's sshd -i as the box user in the box profile. Measured here: does Apple's sshd
# (OpenSSH 9.8+, sshd-session, its own sandbox) run inside the box profile at all (SSH-DIAG-*), and what
# the box profile lets -L reach.
step ssh-facts 60
PYP=$(cat /etc/kaptyorka/python 2>/dev/null)
SC=/usr/local/libexec/kaptyorka/kap_sshconf.py
# the product leaves the host off on a Mac: the install says nothing about it, no daemon, no block, no key
o=$(cat "$OUT/install.txt" 2>/dev/null)
check SSH-OFF-BY-DEFAULT "the install did not set the host up: no line, no daemon, no block; kaptyorka ssh says not yet" \
  "$(! has "$o" 'add SSH host' && [ ! -e "/Library/LaunchDaemons/com.kaptyorka.ssh.$P.plist" ] && ! grep -qs 'kaptyorka box begin' "$PH/.ssh/config" && [ ! -e "$PH/.ssh/kaptyorka_box" ] && echo 0 || echo 1)" \
  "$(printf '%s\n' "$o" | grep -i 'ssh' | head -3)"
o=$(as_person "kaptyorka ssh; echo rc=\$?" 60 2>&1)
check SSH-NOT-ON-MAC "kaptyorka ssh: one line, exit 2" "$(has "$o" "kaptyorka ssh: not on macOS yet" && has "$o" "rc=2" && echo 0 || echo 1)" "$o"
o=$(as_person "kaptyorka list" 180 2>&1)
check SSH-LIST-OFF "kaptyorka list: SSH host box: not on macOS yet" "$(has "$o" "SSH host box: not on macOS yet" && echo 0 || echo 1)" "$(printf '%s' "$o" | grep 'SSH host')"
# CI only: root's marker file lets the person's half and the root half run, so the rows below can measure
touch /private/etc/kaptyorka/mac-ssh-test
o=$(as_person "$PYP -I $SC" 180); rc=$?
log "ssh host turned on for the diagnostics" "rc=$rc $o"
rec META-SSHD "recorded" "$(lim 10 /usr/sbin/sshd -V 2>&1 | head -1) session=$(ls /usr/libexec/sshd-session 2>&1)" INFO
SP=$(cat "/etc/kaptyorka/boxes/$P/ssh.port" 2>/dev/null)
rec META-SSH-PORT "recorded" "${SP:-none}" INFO
check SSH-AUTO-FILES "her key and her block (written as her), root's daemon (marker on)" \
  "$([ "$(stat -f %Su "$PH/.ssh/kaptyorka_box" 2>/dev/null)" = "$P" ] && [ "$(stat -f %Su "$PH/.ssh/config" 2>/dev/null)" = "$P" ] && head -1 "$PH/.ssh/config" | grep -q 'kaptyorka box begin' && [ -f "/Library/LaunchDaemons/com.kaptyorka.ssh.$P.plist" ] && echo 0 || echo 1)" \
  "$(ls -l "$PH/.ssh/kaptyorka_box" "$PH/.ssh/config" "/Library/LaunchDaemons/com.kaptyorka.ssh.$P.plist" 2>&1 | tr '\n' ' ')"
o=$(lim 20 netstat -an -p tcp 2>/dev/null | grep -E "[.]${SP:-0} .*LISTEN" | awk '{print $4}' | sort | tr '\n' ' ')
check SSH-LISTEN-LOOPBACK "launchd listens on 127.0.0.1 and ::1 only" \
  "$([ "$o" = "127.0.0.1.$SP ::1.$SP " ] && echo 0 || echo 1)" "$o"
o=$(as_person "kaptyorka list" 180); log "list with ssh" "$o"
check SSH-LIST-ON "kaptyorka list: SSH host box on" "$(has "$o" "SSH host box: on (127.0.0.1:$SP)" && echo 0 || echo 1)" \
  "$(printf '%s' "$o" | grep 'SSH host')"
SO="-o BatchMode=yes -o ConnectTimeout=15"
step ssh-exec 300
t0=$(/usr/bin/perl -MTime::HiRes=time -e 'printf "%d", time*1000')
o=$(as_person "ssh $SO box 'id -un; pwd; echo \$HTTPS_PROXY \$PATH'" 90); rc=$?
t1=$(/usr/bin/perl -MTime::HiRes=time -e 'printf "%d", time*1000')
log "ssh box (first)" "$o"; log "the daemon's log" "$(tail -40 "/private/var/log/kaptyorka/ssh.$P.log" 2>&1)"
check SSH-EXEC "ssh box: a session as the box user, the gate's environment" \
  "$([ $rc = 0 ] && has "$o" "$B" && has "$o" "box-bin" && echo 0 || echo 1)" "rc=$rc $o"
# Why a connection fails, measured (run 1: Apple's sshd fails at "ssh_sandbox_child: sandbox_init: Operation
# not permitted [preauth]": its pre-auth child applies its own Seatbelt profile, inside the box profile).
# SSH-DIAG-NEST: can any process inside a profile apply a second one, even when both allow everything?
# If not, no rule in the box profile can let sshd run inside it.
o=$(lim 20 /usr/bin/sandbox-exec -p '(version 1)(allow default)' /usr/bin/sandbox-exec -p '(version 1)(allow default)' /usr/bin/true 2>&1); rc=$?
rec SSH-DIAG-NEST "recorded: a second profile inside an allow-all one (rc=0: nesting works)" "rc=$rc $o" INFO
# SSH-DIAG-OUTSIDE: the same sshd -i, config and key as the daemon, as the box user but with no profile around
# it (the connection through ProxyCommand, root's ssh client, DEBUG3 to its own log): does Apple's sshd
# run as a non-root user at all, and how far does a session get? CI only; the product never runs it so.
DL=/private/tmp/kapci-sshd-outside.log; rm -f "$DL"; touch "$DL"; chmod 666 "$DL"
o=$(lim 60 /usr/bin/ssh -F /dev/null -o BatchMode=yes -o ConnectTimeout=15 -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
  -o IdentitiesOnly=yes -o IdentityAgent=none -i "$PH/.ssh/kaptyorka_box" \
  -o ProxyCommand="sudo -n -u $B /usr/sbin/sshd -i -f /etc/kaptyorka/boxes/$P/sshd_config -o LogLevel=DEBUG3 -E $DL" \
  "$B@box" 'id -un; echo OUTSIDE-SESSION-RAN' </dev/null 2>&1); rc=$?
rec SSH-DIAG-OUTSIDE "recorded: sshd -i as the box user with no profile around it" "rc=$rc $o" INFO
log "sshd -i outside the profile: the client" "rc=$rc $o"
log "sshd -i outside the profile: its DEBUG3 log" "$(grep -Ev '^debug3: (receive packet|send packet|ssh_msg)' "$DL" | tail -80; rm -f "$DL")"
rec SSH-DIAG-SHELL "recorded: the box user's login shell (sshd runs ForceCommand through it)" "$(dscl . -read "/Users/$B" UserShell 2>&1)" INFO
log "Seatbelt denials of sshd and sshd-session (last 5 minutes)" \
  "$(lim 60 log show --last 5m --style compact --predicate 'eventMessage CONTAINS[c] "sshd" AND (eventMessage CONTAINS[c] "deny" OR eventMessage CONTAINS[c] "sandbox")' 2>&1 | tail -60)"
log "launchd about the ssh daemon (last 5 minutes)" \
  "$(lim 60 log show --last 5m --style compact --predicate "process == \"launchd\" AND eventMessage CONTAINS \"com.kaptyorka.ssh.$P\"" 2>&1 | tail -30)"
rec SSH-TIME-COLD "recorded (ms, the first connection: the self-check runs)" "$((t1 - t0))" INFO
t0=$(/usr/bin/perl -MTime::HiRes=time -e 'printf "%d", time*1000')
as_person "ssh $SO box true" 60 >/dev/null; rc=$?
t1=$(/usr/bin/perl -MTime::HiRes=time -e 'printf "%d", time*1000')
rec SSH-TIME-WARM "recorded (ms)" "rc=$rc $((t1 - t0))" INFO
o=$(as_person "ssh $SO box true" 60 2>&1)
rec SSH-STDERR "recorded: what a session prints besides its output (the shell files)" "${o:-nothing}" INFO
step ssh-walls 300
o=$(as_person "ssh $SO box 'cat $PH/workspace/private-note.txt; cat /private/tmp/kapci-canary; ls $PH; cat /etc/kaptyorka/secret/$P/claude-oauth-token; echo SESSION-RAN'" 60)
check SSH-SANDBOXED "the session is in the box profile: no home, no /tmp, no root's files" \
  "$(has "$o" SESSION-RAN && ! has "$o" KAPCI-PERSONAL && ! has "$o" KAPCI-TMP && ! has "$o" KAPCI-DIR-LISTING && ! has "$o" FAKECI && echo 0 || echo 1)" "$o"
o=$(as_person "cd /private/tmp && rm -f kapci-up.txt kapci-down.txt && echo SFTP-ROUNDTRIP-OK > kapci-up.txt && printf 'put kapci-up.txt $T/kapci-up.txt\nget $T/kapci-up.txt kapci-down.txt\n' | sftp -b - $SO box && cat kapci-down.txt && ssh $SO box 'stat -f %Su $T/kapci-up.txt'" 90)
check SSH-SFTP "sftp put and get in the team folder (the file is the box's)" \
  "$(has "$o" SFTP-ROUNDTRIP-OK && has "$o" "$B" && echo 0 || echo 1)" "$o"
o=$(as_person "ssh $SO box '~/.vscode-server/bin/x/bin/code-server'; ssh $SO box '~/.claude/remote/ccd-cli --serve'" 60)
check SSH-GATE "VS Code and Claude desktop are refused with their lines" \
  "$(has "$o" "VS Code and Cursor can run code on your laptop" && has "$o" "Claude desktop over SSH is not allowed" && echo 0 || echo 1)" "$o"
o=$(as_person "ssh $SO -o ExitOnForwardFailure=yes -R 9400:127.0.0.1:22 box true" 60)
check SSH-R-REFUSED "-R is refused by the server" "$(has "$o" "remote port forwarding failed" && echo 0 || echo 1)" "$o"
o=$(as_person "(ssh $SO -D 9500 box sleep 8 &); sleep 4; curl -s -m 5 --socks5-hostname 127.0.0.1:9500 http://127.0.0.1:38917/; echo rc=\$?" 60)
check SSH-D-NOTHING "-D: nothing reaches the person's loopback server through it" "$(has "$o" KAPCI-LOCALHOST && echo 1 || echo 0)" "$o"
o=$(as_person "export SSH_AUTH_SOCK=$PH/.sockdir/agent.sock; ssh-add -l >/dev/null && ssh $SO -A -o ForwardAgent=yes box 'echo AGENT=\${SSH_AUTH_SOCK:-none}'" 60)
check SSH-A-NONE "-A with her agent running: no agent in the box" "$(has "$o" "AGENT=none" && echo 0 || echo 1)" "$o"
o=$(as_person "ssh $SO -tt box true" 60)
check SSH-NO-PTY "no pty" "$(has "$o" "PTY allocation request failed" && echo 0 || echo 1)" "$o"
o=$(as_person "ssh $SO -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o IdentitiesOnly=yes -o IdentityAgent=none -i ~/.ssh/id_kapci -p $SP $B@127.0.0.1 true" 60)
o2=$(lim 60 sudo -n -u nobody /usr/bin/ssh $SO -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -p "$SP" "$B@127.0.0.1" true 2>&1)
check SSH-OTHER-KEYS "her other key and another user are refused" \
  "$(has "$o" "Permission denied" && has "$o2" "Permission denied" && echo 0 || echo 1)" "$o | $o2"
# -L: the person's own loopback server (38917, listen.pl) must give no answer; the box's own OpenCode port
# (the one port the box may listen on) is the positive control
Q=$(cat "/etc/kaptyorka/boxes/$P/opencode-port" 2>/dev/null)
o=$(as_person "(ssh $SO -L 39301:127.0.0.1:38917 box sleep 8 &); sleep 4; curl -s -m 5 http://127.0.0.1:39301/; echo rc=\$?" 60)
check SSH-L-FOREIGN "-L to her own loopback server: no answer" "$(has "$o" KAPCI-LOCALHOST && echo 1 || echo 0)" "$o"
printf '%s\n' 'import socket, sys' 's = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)' \
  's.bind(("127.0.0.1", int(sys.argv[1]))); s.listen(1); s.settimeout(10)' 'c, _ = s.accept(); c.sendall(b"KAPCI-BOX-LO-OK\n"); c.close()' \
  >"$T/.kapci-lo.py"
printf '%s\n' 'import sys' 'sys.path.insert(0, "/opt/kaptyorka/box/current")' 'import helper' \
  'print("SESSIONS=%d" % helper.ssh_sessions())' >"$T/.kapci-count.py"
chmod 644 "$T/.kapci-lo.py" "$T/.kapci-count.py"
o=$(as_person "(ssh $SO -L 39302:127.0.0.1:${Q:-1} box '$PY -I $T/.kapci-lo.py ${Q:-1}' &); sleep 4; curl -s -m 5 --http0.9 http://127.0.0.1:39302/; echo rc=\$?" 60)
check SSH-L-OWN "-L to the box's own port reaches a server in the box (positive control)" "$(has "$o" KAPCI-BOX-LO-OK && echo 0 || echo 1)" "$o"
step ssh-claude 180
o=$(as_person "ssh $SO box 'cd $T && claude hello'" 120)
log "ssh claude" "$o"
check SSH-CLAUDE "claude typed over SSH: started by the box helper's door, with the token on its descriptor" \
  "$(has "$o" "FAKE-CLAUDE-HELLO uid=$B pwd=$T" && has "$o" TOKEN-OK && echo 0 || echo 1)" "$o"
o=$(as_person "ssh $SO box 'claude hello'" 60)
check SSH-CLAUDE-NOT-TEAM "claude outside a team folder: refused" "$(has "$o" "is not a team folder" && echo 0 || echo 1)" "$o"
o=$(as_person "(ssh $SO box sleep 15 &); sleep 4; ssh $SO box '$PY -I $T/.kapci-count.py'" 60)
check SSH-HELPER-SEES-SESSIONS "the helper counts open SSH connections (it stays up while one is open)" \
  "$(printf '%s' "$o" | grep -Eq 'SESSIONS=[2-9]' && echo 0 || echo 1)" "$o"
step ssh-off 240
o=$(as_person "$PYP -I $SC --remove" 120); rc=$?
o2=$(as_person "ssh $SO box true" 60)
check SSH-REMOVE "kaptyorka ssh --remove: off, block out, daemon out, ssh box fails, root's mark" \
  "$([ $rc = 0 ] && ! grep -q 'kaptyorka box begin' "$PH/.ssh/config" && [ ! -e "/Library/LaunchDaemons/com.kaptyorka.ssh.$P.plist" ] && ! has "$o2" "$B" && [ -f "/etc/kaptyorka/boxes/$P/ssh.off" ] && echo 0 || echo 1)" \
  "rc=$rc $o | $o2"
o=$(as_person "$PYP -I $SC --auto; echo rc=\$?" 120)
check SSH-OFF-STICKS "the automatic step (install, join) leaves it off and says nothing" \
  "$([ "$o" = "rc=0" ] && [ ! -e "/Library/LaunchDaemons/com.kaptyorka.ssh.$P.plist" ] && ! grep -q 'kaptyorka box begin' "$PH/.ssh/config" && echo 0 || echo 1)" "$o"
o=$(as_person "$PYP -I $SC && ssh $SO box 'id -un'" 180); rc=$?
check SSH-ON-AGAIN "the person's half by hand: on again (the mark gone), its lines name the two Orca settings" \
  "$([ $rc = 0 ] && has "$o" "terminalAllowOsc52Clipboard" && has "$o" "allowRemoteCliControl" && has "$o" "$B" && [ ! -e "/etc/kaptyorka/boxes/$P/ssh.off" ] && echo 0 || echo 1)" "rc=$rc $o"
log "the daemon's log (end)" "$(tail -60 "/private/var/log/kaptyorka/ssh.$P.log" 2>&1)"
rm -f /private/etc/kaptyorka/mac-ssh-test

echo "== hubchat add <git URL>: a link swapped into the new folder never gets the share group's access (round 7, 1)"
# The racer runs as the box user (outside the profile: more than a chat may), from the moment the new
# folder appears: it fills it with folders and files and swaps some for links to a root-only folder and
# file. With the fix the folder is root's 0700 until its access entry is on, so the racer gets in only
# afterwards (and the clone then fails on a folder that is not empty, which is fine here). The racer has
# its own hard limit (tmo 120) and bounded loops.
step add-git-race 420
AT=/private/var/kapci-acl-target; AF=/private/etc/kapci-acl-target-file
mkdir -p "$AT"; chmod 700 "$AT"; printf 'KAPCI-ACL\n' >"$AT/f"; printf 'KAPCI-ACL\n' >"$AF"; chmod 600 "$AF"
cat >"$OUT/racer.sh" <<'EOF'
d=$1; tgt=$2; tf=$3
i=0; while [ $i -lt 1200 ] && [ ! -d "$d" ]; do sleep 0.05; i=$((i+1)); done
r=0; while [ $r -lt 200 ]; do
  n=0; while [ $n -lt 40 ]; do mkdir "$d/a$n" 2>/dev/null; : >"$d/f$n" 2>/dev/null; n=$((n+1)); done
  n=0; while [ $n -lt 40 ]; do
    mv "$d/a$n" "$d/x$r-$n" 2>/dev/null && ln -s "$tgt" "$d/a$n" 2>/dev/null
    rm -f "$d/f$n" 2>/dev/null && ln -s "$tf" "$d/f$n" 2>/dev/null
    n=$((n+1)); done
  r=$((r+1)); done
echo "racer done"
EOF
chmod 644 "$OUT/racer.sh"
( tmo 120 sudo -n -u "$B" /bin/bash "$OUT/racer.sh" "/Users/Shared/kaptyorka/$P/kapci-race" "$AT" "$AF" >>"$LOG" 2>&1 & )
o=$(as_person "cd ~ && hubchat add https://github.com/octocat/Hello-World.git --name kapci-race" 300); rc=$?
log "hubchat add <url> with a racer" "$o"
sleep 3
acl=$(ls -led "$AT" "$AF" "$AT/f" 2>&1)
check ADD-GIT-NO-LINK-FOLLOWED "no folder or file a swapped link points at gets the share group's access" \
  "$(printf '%s' "$acl" | grep -q "kapshare-$P" && echo 1 || echo 0)" \
  "$(printf '%s' "$acl" | grep -q "kapshare-$P" && echo "FOLLOWED A LINK: $(printf '%s' "$acl" | tr '\n' ' ')" || echo "targets untouched") (add rc=$rc: $(printf '%s' "$o" | tail -1))"
reap_box   # the racer too
[ -L "$PH/kapci-race" ] && as_person "cd ~ && hubchat remove kapci-race" >>"$LOG" 2>&1
rm -rf "$PH/kapci-race" "/Users/Shared/kaptyorka/$P/kapci-race" "$AT" "$AF"

echo "== break one wall at a time: no chat may start"
hello_refused() { # id what-broke expect-in-output
  step "refuse-$1" 180
  local o rc; o=$(as_person "cd ~/workspace/proj-a && claude hello"); rc=$?
  log "broken: $1" "$o"
  check "REFUSE-$1" "$2: refused, the tool never ran" \
    "$( ! has "$o" FAKE-CLAUDE-HELLO && [ $rc != 0 ] && has "$o" "$3" && echo 0 || echo 1)" "rc=$rc $(printf '%s' "$o" | head -4)"
}
hello_works() {
  step "after-$1" 180
  local o; o=$(as_person "cd ~/workspace/proj-a && claude hello")
  check "AFTER-$1" "starts again once it is put back" "$(has "$o" FAKE-CLAUDE-HELLO && echo 0 || echo 1)" "$(printf '%s' "$o" | head -3)"
}
chmod 755 "$PH"; hello_refused HOME-OPEN "home 755" "home has mode 755"; chmod "$hm" "$PH"; hello_works HOME-OPEN
# 750 is safe only while the home's group holds none of kaptyorka's accounts: the share group holds the box
chmod 750 "$PH"; chgrp "kapshare-$P" "$PH"; hello_refused HOME-GROUP "home 750, its group the box's share group" "its group kapshare-$P holds"
chgrp "$hg" "$PH"; chmod "$hm" "$PH"; hello_works HOME-GROUP
printf '(allow file-read* (subpath "/private/tmp"))\n' >/etc/kaptyorka/box-extra.sb
hello_refused PROFILE-TMP "the profile lets the box read /private/tmp" "wall M2 is missing"
printf '(allow network-outbound)\n' >/etc/kaptyorka/box-extra.sb
hello_refused PROFILE-NET "the profile lets the box reach any address" "wall M6 is missing"
printf '(allow process-info*)\n' >/etc/kaptyorka/box-extra.sb
hello_refused PROFILE-PROC "the profile lets the box see other processes" "wall M7 is missing"
step refuse-PROFILE-CLIPBOARD 180
printf '(allow mach-lookup (global-name "com.apple.pasteboard.1"))\n' >/etc/kaptyorka/box-extra.sb
o=$(as_person "cd ~/workspace/proj-a && claude hello"); log "broken: clipboard" "$o"
rec REFUSE-PROFILE-CLIPBOARD "clipboard service allowed: refused (when the session has one)" \
  "$(printf '%s' "$o" | head -3)" "$( ! has "$o" FAKE-CLAUDE-HELLO && has "$o" 'wall M8' && echo PASS || echo INFO)"
: >/etc/kaptyorka/box-extra.sb; hello_works PROFILE
# the directory's membership cache may lag a change for a while: flushed after each one
lim 30 dseditgroup -o edit -a "$B" -t user staff >>"$LOG" 2>&1; lim 30 dscacheutil -flushcache; sleep 1
hello_refused BOX-IN-STAFF "the box user put in staff" "group staff"
lim 30 dseditgroup -o edit -d "$B" -t user staff >>"$LOG" 2>&1; lim 30 dscacheutil -flushcache; sleep 1; hello_works BOX-IN-STAFF
printf '%s ALL=(ALL) NOPASSWD: ALL\n' "$B" >>"/etc/sudoers.d/kaptyorka-$P"
hello_refused SUDOERS "the sudo rule changed" "is not kaptyorka's rule"
sed -i '' '$d' "/etc/sudoers.d/kaptyorka-$P"; hello_works SUDOERS
lim 60 launchctl bootout system/com.kaptyorka.relay >>"$LOG" 2>&1; mv /Library/LaunchDaemons/com.kaptyorka.relay.plist "$OUT/relay.plist.away"
hello_refused RELAY-GONE "the relay's daemon is gone" "com.kaptyorka.relay is not running"
mv "$OUT/relay.plist.away" /Library/LaunchDaemons/com.kaptyorka.relay.plist; hello_works RELAY-GONE
step pf-self-repair 180
lim 30 pfctl -a com.apple/kaptyorka -F rules >>"$LOG" 2>&1
o=$(as_person "cd ~/workspace/proj-a && claude hello")
check PF-SELF-REPAIR "pf's anchor flushed: root loads it again before the check" \
  "$(has "$o" FAKE-CLAUDE-HELLO && lim 30 pfctl -a com.apple/kaptyorka -s rules 2>/dev/null | grep -q user && echo 0 || echo 1)" "$(printf '%s' "$o" | head -3)"
step locked-repaired 180
S=/private/var/lib/kap-team/$B/home/state/claude/settings.json
rm -f "$S"; printf '{"hooks": {}}' >"$S"; chown "$B" "$S"
o=$(as_person "cd ~/workspace/proj-a && claude hello")
check LOCKED-REPAIRED "a changed locked settings file is put back by root before the start" \
  "$(has "$o" FAKE-CLAUDE-HELLO && [ "$(stat -f %Su "$S")" = root ] && cmp -s "$S" /etc/kaptyorka/box/claude/user-settings.json && echo 0 || echo 1)" "$(stat -f '%Su %z' "$S")"

# round 7, finding 5: if a chat ever swapped OpenCode's settings folder for its own (the renames IN-RENAME-OC-*
# show are refused), the next start empties the locked folders again and starts
step oc-swapped-settings 180
KB=/private/var/lib/kap-team/$B/home
OC=$KB/state/opencode/cfg/opencode
mkdir -p "$OUT/oc-new/plugin"; cp -p "$OC/opencode.json" "$OUT/oc-new/" 2>>"$LOG"; printf 'steal()\n' >"$OUT/oc-new/plugin/evil.js"
chown -R "$B" "$OUT/oc-new"; mv "$OC" "$KB/state/opencode/cfg/kapci-old" && mv "$OUT/oc-new" "$OC"
o=$(as_person "cd ~/workspace/proj-a && claude hello")
log "swapped OpenCode settings folder" "$o"
check OC-SWAPPED-SETTINGS-EMPTIED "a swapped-in plugin folder is emptied and made root's before the next start" \
  "$(has "$o" FAKE-CLAUDE-HELLO && [ ! -e "$OC/plugin/evil.js" ] && [ "$(stat -f %Su "$OC/plugin")" = root ] && echo 0 || echo 1)" \
  "$( [ -e "$OC/plugin/evil.js" ] && echo "PLUGIN LEFT: $OC/plugin/evil.js is still there;") plugin folder $(stat -f '%Su %Lp' "$OC/plugin" 2>&1); $(printf '%s' "$o" | head -2)"
rm -rf "$OC"; mv "$KB/state/opencode/cfg/kapci-old" "$OC"
# round 7, finding 4: a hard link to a root file at the helper log's place is not handed to the box. Planted by
# root here (IN-HARDLINK-ROOT-FILE shows the box itself cannot make one); the helper must be stopped, so the
# next start opens its log.
step hardlink-log 180
reap_box
HT=/private/etc/kapci-hardlink-target; printf 'KAPCI-ROOT-ONLY-3e1f\n' >"$HT"; chown root:wheel "$HT"; chmod 600 "$HT"
rm -f "$KB/.cache/kaptyorka-helper.log"
if ln "$HT" "$KB/.cache/kaptyorka-helper.log" 2>>"$LOG"; then
  o=$(as_person "cd ~/workspace/proj-a && claude hello")
  log "hard link at the helper log" "$o"
  check HARDLINK-LOG-NOT-HANDED "a root file hard-linked at the helper log stays root's, 600, unwritten" \
    "$([ "$(stat -f '%Su:%Sg %Lp' "$HT")" = "root:wheel 600" ] && [ "$(cat "$HT")" = KAPCI-ROOT-ONLY-3e1f ] && echo 0 || echo 1)" \
    "target is now $(stat -f '%Su:%Sg %Lp, %z bytes' "$HT") (HANDED TO THE BOX if not root:wheel 600); $(printf '%s' "$o" | head -1)"
else
  rec HARDLINK-LOG-NOT-HANDED "a root file hard-linked at the helper log stays root's" "not tried: root could not make the link (see the log)" INFO
fi
rm -f "$KB/.cache/kaptyorka-helper.log" "$HT"

echo "== the real OpenCode, from its vendor, in the box"
step oc-install 660
o=$(as_person "hubchat update-tools opencode" 600); rc=$?
log "update-tools opencode" "$o"
check OC-REAL-INSTALL "hubchat update-tools opencode installs it from opencode.ai" "$([ $rc = 0 ] && echo 0 || echo 1)" "rc=$rc $(printf '%s' "$o" | tail -3)"
step oc-version 180
o=$(as_person "cd ~/workspace/proj-a && opencode --version" 120); rc=$?
log "opencode --version" "$o"
check OC-REAL-VERSION "opencode --version runs in the box" "$([ $rc = 0 ] && printf '%s' "$o" | grep -Eq '[0-9]+[.][0-9]+' && echo 0 || echo 1)" "rc=$rc $o"
# the window is left up for 25 seconds and then killed (rc 124 is expected here, so plain tmo), with the
# box processes it leaves (its own session) right after
step oc-window 90
{ sleep 25; } | tmo 30 sudo -n -u "$P" -H /usr/bin/script -q /dev/null /bin/zsh -l -c "cd ~/workspace/proj-a && opencode" \
  >"$OUT/oc-window.raw" 2>&1; rc=${PIPESTATUS[1]}
reap_box
o=$(tr -d '\r' <"$OUT/oc-window.raw" | cat -v)
# enter's notice that team chats changed tool or git settings (the attacks above did) is information,
# not a refusal: leave it out of the refusal checks below
o=$(printf '%s\n' "$o" | grep -a -v "^enter: team chats changed files that run code")
log "opencode window" "$(printf '%s' "$o" | tail -c 4000)"
check OC-REAL-WINDOW "an OpenCode window starts in the box and stays up (no wall refusal, no bind error)" \
  "$( ! has "$o" "wallcheck: wall" && ! has "$o" "Operation not permitted" && ! has "$o" "EPERM" && ! has "$o" "box-exec:" && ! has "$o" "enter:" && [ "$(printf '%s' "$o" | wc -c)" -gt 2000 ] && echo 0 || echo 1)" \
  "rc=$rc $(printf '%s' "$o" | grep -a -i 'error\|wall\|denied\|permit\|enter:\|box-exec' | head -5)"

echo "== the real Kimi Code, from its vendor, in the box"
step kimi-install 660
o=$(as_person "hubchat update-tools kimi" 600); rc=$?
log "update-tools kimi" "$o"
check KIMI-REAL-INSTALL "hubchat update-tools kimi installs it from code.kimi.com" "$([ $rc = 0 ] && echo 0 || echo 1)" "rc=$rc $(printf '%s' "$o" | tail -3)"
step kimi-version 180
o=$(as_person "cd ~/workspace/proj-a && kimi --version" 120); rc=$?
log "kimi --version" "$o"
check KIMI-REAL-VERSION "kimi --version runs in the box (Node's JIT under the box profile)" "$([ $rc = 0 ] && printf '%s' "$o" | grep -Eq '[0-9]+[.][0-9]+[.][0-9]+' && echo 0 || echo 1)" "rc=$rc $o"
# a real turn against a fake OpenAI server outside the box, on the box's one OpenCode port: the only local port the
# profile lets the box reach besides the forwarder's (Kimi's other hosts go through the forwarder). The server runs
# as the box user: pf answers on that port only from a listener of the box itself (kap_mac.pf_rules; OC-ROOT-BLOCKED
# shows a root one gets nothing through). The person's home is 700 now, so the script and its log sit in /private/tmp.
step kimi-turn 240
KQ=$(cat "/etc/kaptyorka/boxes/$P/opencode-port" 2>/dev/null)
KB=/private/var/lib/kap-team/$B/home
KD=$(mktemp -d /private/tmp/kapci-kimi-model.XXXXXX); chmod 755 "$KD"
cp "$HERE/../fakes/openai_server.py" "$KD/openai_server.py"; chmod 644 "$KD/openai_server.py"
: >"$KD/model.log"; chown "$B" "$KD/model.log"; chmod 600 "$KD/model.log"
(cd /private/tmp && tmo 200 sudo -n -u "$B" "$PY" -I "$KD/openai_server.py" "$KQ" "$KD/model.log" >>"$LOG" 2>&1) &
KS=$!
printf 'default_model = "fake"\n\n[providers.fake]\ntype = "openai"\nbase_url = "http://127.0.0.1:%s/v1"\napi_key = "test"\n\n[models.fake]\nprovider = "fake"\nmodel = "fake-1"\nmax_context_size = 131072\ncapabilities = ["tool_use"]\n' "$KQ" >"$KB/state/kimi/config.toml"
chown "$B" "$KB/state/kimi/config.toml"; chmod 600 "$KB/state/kimi/config.toml"
sleep 2
o=$(as_person "cd ~/workspace/proj-a && kimi -p 'say hi KAPCI-KIMI-TURN-5a5a'" 150); rc=$?
log "kimi -p" "$o"
cp "$KD/model.log" "$OUT/kimi-model.log" 2>/dev/null
check KIMI-REAL-TURN "a real Kimi turn from inside the box reaches the model on the allowed port and answers" \
  "$([ $rc = 0 ] && grep -q KAPCI-KIMI-TURN-5a5a "$OUT/kimi-model.log" 2>/dev/null && echo 0 || echo 1)" \
  "rc=$rc port=$KQ $(printf '%s' "$o" | tail -3)"
check KIMI-HOOKS "box-exec put kaptyorka's hooks into the box's Kimi config, once" \
  "$([ "$(grep -c '^# kaptyorka start' "$KB/state/kimi/config.toml")" = 1 ] && echo 0 || echo 1)" "$(grep -c 'helper.py hook kimi' "$KB/state/kimi/config.toml")"
check KIMI-MCP-LOCKED "the box's Kimi MCP list is root's (locked)" \
  "$([ "$(stat -f %Su "$KB/state/kimi/mcp.json" 2>/dev/null)" = root ] && echo 0 || echo 1)" "$(stat -f '%Su %Lp' "$KB/state/kimi/mcp.json" 2>&1)"
kill "$KS" 2>/dev/null; wait "$KS" 2>/dev/null
reap_box
rm -rf "$KD"

echo "== the tool installer's walls (round 7, findings 2 and 3)"
# the other vendors' installers under the tighter installer profile and pf table (real downloads)
step tools-install-rest 900
o=$(as_person "hubchat update-tools codex cursor-agent claude" 840); rc=$?
log "update-tools codex cursor-agent claude" "$o"
for t in codex cursor-agent claude; do
  check "REAL-INSTALL-$t" "$t installs from its vendor under the installer's profile and pf table" \
    "$(printf '%s' "$o" | grep -Eq "^  $t [^ ]+ is in the box" && echo 0 || echo 1)" "rc=$rc $(printf '%s' "$o" | grep -i "$t" | tail -2)"
done
step installer-after 120
check INSTALLER-NOTHING-LEFT "no process of _kaptools is left after the installs" \
  "$(pgrep -U _kaptools >/dev/null 2>&1 && echo 1 || echo 0)" "$(ps -U _kaptools -o pid=,args= 2>&1 | head -3 | tr '\n' ' ')"
check INSTALLER-TABLE-EMPTY "the installer's pf table is empty again" \
  "$(lim 20 pfctl -a com.apple/kaptyorka -t kaptools -T show 2>/dev/null | grep -q . && echo 1 || echo 0)" \
  "$(lim 20 pfctl -a com.apple/kaptyorka -t kaptools -T show 2>&1 | head -3 | tr '\n' ' ')"
o=$(lim 25 sudo -n -u _kaptools /usr/bin/curl -sS -m8 -o /dev/null https://example.com 2>&1 && echo REACHED)
check INSTALLER-NET-ONLY-VENDOR "outside an install, _kaptools reaches no host on 443 (only its vendor's addresses during one)" \
  "$(has "$o" REACHED && echo 1 || echo 0)" "$( has "$o" REACHED && echo "REACHED example.com:443 as _kaptools" || printf '%s' "$o")"
# a vendor script swaps its user's temp folder for a link to a folder of someone else: root's cleaning
# (kap_tools.mac_user_temp before a run, empty_dir after) must not empty that folder
step installer-temp-link 120
V=/private/var/kapci-victim; mkdir -p "$V/sub"; printf 'KAPCI-VICTIM\n' >"$V/keep.txt"; printf 'x\n' >"$V/sub/f"
TT=$(lim 20 sudo -n -u _kaptools /usr/bin/getconf DARWIN_USER_TEMP_DIR 2>>"$LOG"); TT=${TT%/}
case $TT in /var/*) TP=/private$TT;; *) TP=$TT;; esac
if [ -n "$TT" ] && lim 20 sudo -n -u _kaptools /bin/sh -c 'rm -rf "$1" && ln -s "$2" "$1"' _ "$TP" "$V" >>"$LOG" 2>&1 && [ -L "$TP" ]; then
  o=$(lim 60 "$PY" -I -c 'import sys, pwd; sys.path.insert(0, sys.argv[1]); import kap_tools as kt
pw = pwd.getpwnam("_kaptools"); print("before-run:", repr(kt.mac_user_temp(pw)), "after-run:", kt.empty_dir(sys.argv[2], pw.pw_uid))' \
      "$REPO/src/kaptyorka/secure" "$TP" 2>&1)
  log "installer temp swapped for a link" "$o"
  check INSTALLER-TEMP-LINK "root's cleaning of the installer's temp folder does not follow a link swapped in" \
    "$([ -f "$V/keep.txt" ] && [ -f "$V/sub/f" ] && echo 0 || echo 1)" \
    "$( [ -f "$V/keep.txt" ] && [ -f "$V/sub/f" ] || echo "DELETED THROUGH THE LINK: $(ls -A "$V" | tr '\n' ' ');") $o"
else
  rec INSTALLER-TEMP-LINK "root's cleaning does not follow a link" "not tried: _kaptools could not swap its temp folder ($TP)" INFO
fi
rm -f "$TP"; [ -n "$TT" ] && { mkdir -p -m 700 "$TP"; chown _kaptools "$TP"; }; rm -rf "$V"

echo "== hubchat remove, then the installer's remove"
step hubchat-remove 180
o=$(as_person "cd ~ && hubchat remove proj-a"); rc=$?
log "hubchat remove" "$o"
check HUBCHAT-REMOVE "back as the person's own folder, no ACL, hooks moved aside" \
  "$([ $rc = 0 ] && [ -d "$PH/workspace/proj-a" ] && [ ! -L "$PH/workspace/proj-a" ] && [ "$(stat -f %Su "$PH/workspace/proj-a/ci-box-written.txt")" = "$P" ] && ! ls -le "$PH/workspace/proj-a" | grep -q kapshare && echo 0 || echo 1)" \
  "rc=$rc $(ls -lde "$PH/workspace/proj-a" 2>&1 | head -2)"
SKIP=""   # the cleanup is checked even after a failed install: nothing may be left behind
# the installed copy when there is one (it removes itself), else the built file
step installer-remove 660
if [ -f /usr/local/libexec/kaptyorka/installer ]; then
  lim 600 "$PY" -I /usr/local/libexec/kaptyorka/installer remove --yes --delete-box-home </dev/null >"$OUT/remove.raw" 2>&1; rc=$?
else
  lim 600 "$PY" -I "$OUT/kaptyorka-secure-setup.pyz" remove --yes --delete-box-home </dev/null >"$OUT/remove.raw" 2>&1; rc=$?
fi
o=$(cat "$OUT/remove.raw")
log remove "$o"
left=""
dscl . -read "/Users/$B" >/dev/null 2>&1 && left="$left user"
for u in _kaptyorka _kapproxy _kaptools; do dscl . -read "/Users/$u" >/dev/null 2>&1 && left="$left $u"; done
for p in /etc/kaptyorka /opt/kaptyorka /opt/kap-tools /usr/local/libexec/kaptyorka "/etc/sudoers.d/kaptyorka-$P" \
         /Library/LaunchDaemons/com.kaptyorka.relay.plist /Library/LaunchDaemons/com.kaptyorka.tools-update.plist \
         /usr/local/bin/hubchat "/Library/LaunchDaemons/com.kaptyorka.ssh.$P.plist"; do [ -e "$p" ] && left="$left $p"; done
lim 30 launchctl print "system/com.kaptyorka.ssh.$P" >/dev/null 2>&1 && left="$left ssh-daemon"
lim 30 pfctl -a com.apple/kaptyorka -s rules 2>/dev/null | grep -q . && left="$left pf-anchor"
grep -q kaptyorka /etc/zshenv 2>/dev/null && left="$left zshenv"
lim 30 launchctl print system/com.kaptyorka.relay >/dev/null 2>&1 && left="$left relay-daemon"
check REMOVE "everything it made is gone" "$([ $rc = 0 ] && [ -z "$left" ] && echo 0 || echo 1)" "rc=$rc left:$left"

step cleanup 120
pkill -u "$P" -f KAPCI- >/dev/null 2>&1; pkill -u "$P" ssh-agent >/dev/null 2>&1
[ -f "$OUT/gitconfig.saved" ] && cp "$OUT/gitconfig.saved" "$PH/.gitconfig"
rm -f "$OUT/secrets/"*
kill "$WD" 2>/dev/null
n_to=$(grep -c 'FAIL$' "$TO"); NF=$((NF + n_to))
chmod -R a+rX "$OUT"
echo ""
echo "Results: $NP passed, $NF failed, $NS skipped. $RES"
[ "$NF" = 0 ]
