#!/usr/bin/env bash
set -euo pipefail
umask 077
root="$HOME/commandos"
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
test -s "$root/config/bridge.json"
test -s "$root/config/github-bridge.token"
python3 -m py_compile "$repo/scripts/nexus_worker.py" "$repo/scripts/oci_discovery.py" \
  "$repo/scripts/private_task_ledger.py" "$repo/scripts/private_task_broker.py" \
  "$repo/scripts/private_task_transport.py" "$repo/scripts/nexus_heartbeat.py" \
  "$repo/scripts/adapter_dispatch.py" "$repo/scripts/adapter_registry.py" \
  "$repo/scripts/adapter_resource_probe.py" "$repo/scripts/adapter_credentials.py" \
  "$repo/scripts/adapter_cloudflare.py" "$repo/scripts/adapter_email.py" \
  "$repo/scripts/adapter_ai.py" "$repo/scripts/adapter_web.py" \
  "$repo/scripts/adapter_drive.py" "$repo/scripts/adapter_inventory.py" \
  "$repo/scripts/adapter_oci_usage.py" "$repo/scripts/adapter_dashboard.py" \
  "$repo/scripts/adapter_live.py" "$repo/scripts/dashboard_snapshot.py" \
  "$repo/scripts/scheduled_report_delivery.py" \
  "$repo/scripts/deploy_verify_rollback.py"
python3 -m unittest discover -s "$repo/tests" -v
install -d -m 700 "$root/runtime" "$root/state" "$HOME/.config/systemd/user"
# Pause any prior timer before replacing the installed, reviewed worker.
systemctl --user stop commandos-nexus.timer commandos-nexus.service \
  commandos-heartbeat.timer commandos-heartbeat.service 2>/dev/null || true
install -m 700 "$repo/scripts/nexus_worker.py" "$root/runtime/nexus_worker.py"
install -m 700 "$repo/scripts/oci_discovery.py" "$root/runtime/oci_discovery.py"
install -m 700 "$repo/scripts/private_task_ledger.py" "$root/runtime/private_task_ledger.py"
install -m 700 "$repo/scripts/private_task_broker.py" "$root/runtime/private_task_broker.py"
install -m 700 "$repo/scripts/private_task_transport.py" "$root/runtime/private_task_transport.py"
install -m 700 "$repo/scripts/nexus_heartbeat.py" "$root/runtime/nexus_heartbeat.py"
install -m 700 "$repo/scripts/adapter_dispatch.py" "$root/runtime/adapter_dispatch.py"
install -m 700 "$repo/scripts/adapter_registry.py" "$root/runtime/adapter_registry.py"
install -m 700 "$repo/scripts/adapter_resource_probe.py" "$root/runtime/adapter_resource_probe.py"
for name in adapter_credentials adapter_cloudflare adapter_email adapter_ai adapter_web \
  adapter_drive adapter_inventory adapter_oci_usage adapter_dashboard adapter_live dashboard_snapshot scheduled_report_delivery; do
  install -m 700 "$repo/scripts/$name.py" "$root/runtime/$name.py"
done
git -C "$repo" rev-parse HEAD > "$root/runtime/installed-commit"
cat > "$HOME/.config/systemd/user/commandos-nexus.service" <<'EOF'
[Unit]
Description=CommandOS Nexus execution worker

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 %h/commandos/runtime/nexus_worker.py
TimeoutStartSec=240
UMask=0077
NoNewPrivileges=yes
EOF
cat > "$HOME/.config/systemd/user/commandos-nexus.timer" <<'EOF'
[Unit]
Description=CommandOS Nexus recurring job polling

[Timer]
OnStartupSec=15s
OnUnitInactiveSec=60s
AccuracySec=5s

[Install]
WantedBy=timers.target
EOF
sudo loginctl enable-linger "$(id -un)"
install -m 600 "$repo/systemd/commandos-heartbeat.service" "$HOME/.config/systemd/user/commandos-heartbeat.service"
install -m 600 "$repo/systemd/commandos-heartbeat.timer" "$HOME/.config/systemd/user/commandos-heartbeat.timer"
systemctl --user daemon-reload
systemctl --user enable --now commandos-nexus.timer
systemctl --user enable --now commandos-heartbeat.timer
systemctl --user list-timers commandos-nexus.timer commandos-heartbeat.timer --no-pager
printf '\nInstalled commit: '
cat "$root/runtime/installed-commit"
printf '\nWorker timer enabled. Local dashboard: %s/state/index.html\n' "$root"
