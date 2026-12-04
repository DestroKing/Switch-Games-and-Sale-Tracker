#!/usr/bin/env bash
set -euo pipefail

data=/var/lib/switch-tracker
pass=/etc/switch-tracker/backup.pass          # mode 600, one line, 33+ random bytes
source /etc/switch-tracker/backup.env         # BACKUP_PAR_URL only

[[ -r $pass && $(wc -c < "$pass") -ge 33 ]] || { echo "backup passphrase missing or short" >&2; exit 1; }
[[ $BACKUP_PAR_URL == https://*/o/ ]] || { echo "BACKUP_PAR_URL must end in /o/" >&2; exit 1; }

stamp=$(date -u +%Y%m%d-%H%M%S)
work=$(mktemp -d); trap 'rm -rf -- "$work"' EXIT
chmod 711 "$work"
install -d -o tracker -g tracker -m 700 "$work/$stamp"

if [[ -f $data/tracker.db ]]; then
  # As tracker, NOT root: opening a WAL database as root can leave root-owned -wal/-shm
  # files behind, and the next worker then fails with "readonly database".
  runuser -u tracker -- /opt/switch-tracker/.venv/bin/python -c \
    'import sqlite3,sys; sqlite3.connect(sys.argv[1], timeout=30.0).execute("VACUUM INTO ?", (sys.argv[2],))' \
    "$data/tracker.db" "$work/$stamp/tracker.db"
  [[ $(sqlite3 "$work/$stamp/tracker.db" 'PRAGMA integrity_check') == ok ]] || {
    echo "tracker.db integrity check failed" >&2
    exit 1
  }
fi

(
  cd "$data"
  shopt -s nullglob
  files=(*.local.json)
  [[ -f settings.json ]] && files+=(settings.json)
  if (( ${#files[@]} > 0 )); then
    tar -czf "$work/$stamp/config.tgz" "${files[@]}"
  fi
)

tar -C "$work" -cf - "$stamp" | gpg --batch --yes --pinentry-mode loopback --passphrase-file "$pass" \
    --symmetric --cipher-algo AES256 -o "$work/$stamp.tar.gpg"
curl --fail --silent --show-error -X PUT --data-binary @"$work/$stamp.tar.gpg" \
    -K - <<< "url = \"${BACKUP_PAR_URL}switch-tracker-$stamp.tar.gpg\""
install -o tracker -g tracker -m 644 /dev/null "$data/offsite-backup.ok"
