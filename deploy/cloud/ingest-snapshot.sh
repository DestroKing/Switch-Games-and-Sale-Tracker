#!/usr/bin/env bash
# Locked-down VM wrapper for store-scoped snapshot ingestion.
# Installed root-owned (0755) at /opt/switch-tracker/deploy/cloud/ingest-snapshot.sh
# and invoked as user `tracker` via sudoers + OpenSSH forced command:
#
#   /etc/sudoers.d/switch-tracker-ingest:
#     ubuntu ALL=(tracker) NOPASSWD: /opt/switch-tracker/deploy/cloud/ingest-snapshot.sh
#
#   /home/ubuntu/.ssh/authorized_keys:
#     command="sudo -n -u tracker /opt/switch-tracker/deploy/cloud/ingest-snapshot.sh",restrict ssh-ed25519 AAAA... switch-tracker-sync
#
# Takes NO untrusted arguments from SSH; stdin carries the (optionally gzipped)
# JSON snapshot and the allowlist comes strictly from /etc/switch-tracker/app.env.
set -euo pipefail

if [[ -r /etc/switch-tracker/app.env ]]; then
  set -a
  # shellcheck disable=SC1091
  source /etc/switch-tracker/app.env
  set +a
fi

ALLOW_STORES="${TRACKER_INGEST_STORES:-playasia,amazon_in}"
exec /opt/switch-tracker/.venv/bin/python -m switch_tracker ingest-snapshot \
  --input - \
  --allow-stores "${ALLOW_STORES}"
