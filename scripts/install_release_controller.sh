#!/usr/bin/env bash
set -euo pipefail
umask 077
root="$HOME/commandos"
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
expected="${1:?Supply the reviewed full commit SHA}"
[[ "$expected" =~ ^[0-9a-f]{40}$ ]]
test "$(git -C "$repo" rev-parse HEAD)" = "$expected"
test -z "$(git -C "$repo" status --porcelain)"
test -s "$root/runtime/installed-commit"
systemctl --user is-active --quiet commandos-nexus.timer
test "$(loginctl show-user "$(id -un)" -p Linger --value)" = yes
python3 -m unittest discover -s "$repo/tests" -v
control="$root/release-controller"
test ! -e "$control/bin"
install -d -m 700 "$control/bin" "$HOME/.config/systemd/user"
for name in release_controller reconcile_release activate_release stage_release \
            release_approval_intake approval_evidence release_evidence import_release_artifact; do
  install -m 700 "$repo/scripts/$name.py" "$control/bin/$name.py"
done
install -m 600 "$repo/systemd/commandos-release.service" "$HOME/.config/systemd/user/"
install -m 600 "$repo/systemd/commandos-release.timer" "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now commandos-release.timer
systemctl --user start commandos-release.service
systemctl --user is-active commandos-release.timer
