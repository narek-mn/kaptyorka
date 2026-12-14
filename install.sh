#!/usr/bin/env bash
# Installs kaptyorka's locked box on this laptop (Linux or macOS): asks for your personal link,
# checks the installer's signature against the release key, then runs it with sudo.
#   curl -fsSL https://raw.githubusercontent.com/narek-mn/kaptyorka/main/install.sh | bash
#   (or: ... | bash -s 'LINK')
# The key below must be the same as the one in README.md and kap_release.py (a test checks it).
set -u
LINK="${1:-}"
if [ -z "$LINK" ]; then
  # stdin is this script when piped from curl: ask on the terminal
  read -rp "Paste your personal link and press Enter: " LINK </dev/tty || { echo "No terminal to ask on: run  bash -s 'LINK'"; exit 1; }
fi
LINK="${LINK//[[:space:]]/}"
case "$LINK" in https://*/i/*) ;; *) echo "That does not look like a personal link (https://.../i/...)."; exit 1;; esac
KEY='ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFlBZMStV2TjGUzscLlYFwmbU5+sFqTQmmWjGLa8UPYo'
D="$(mktemp -d)" || exit 1
cd "$D" || exit 1
if [ "$(uname)" = Darwin ]; then sha256() { shasum -a 256 "$@"; }; PY=/Library/Frameworks/Python.framework/Versions/Current/bin/python3; else sha256() { sha256sum "$@"; }; PY=python3; fi
B="${LINK%%#*}"; U="${B%/i/*}/i/$(printf 'kaptyorka-release:%s' "${B##*/}" | sha256 | cut -c1-64)/release"
curl -fksS -o kaptyorka-secure-setup.pyz "$U/kaptyorka-secure-setup.pyz" -o release.manifest "$U/release.manifest" -o release.manifest.sig "$U/release.manifest.sig" || { echo "Download failed: is the link right and the hub reachable?"; exit 1; }
echo "kaptyorka-release namespaces=\"kaptyorka-release\" $KEY" > release.signers
ssh-keygen -Y verify -f release.signers -I kaptyorka-release -n kaptyorka-release -s release.manifest.sig < release.manifest \
  && grep -qx "sha256=$(sha256 kaptyorka-secure-setup.pyz | cut -d' ' -f1)" release.manifest \
  && sudo "$PY" -I kaptyorka-secure-setup.pyz install --personal "$LINK"
rc=$?
cd / && rm -rf "$D"
exit $rc
