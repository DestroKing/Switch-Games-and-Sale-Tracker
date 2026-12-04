# Cloud VM Deployment Runbook

Single-VM Linux deployment using systemd, Caddy, SQLite, and Playwright (no Docker).
Public read-only view at `https://<host>/`; admin view and controls at `https://<host>/admin/` behind Caddy `basic_auth` + `X-Tracker-Admin` + `CloudGuard`.

---

## Configuration files (`/etc/switch-tracker/`, mode `0600`)

Templates live in `deploy/cloud/env/`. Never commit real values or hostnames.

| File | Variables | Loaded by |
|---|---|---|
| `/etc/switch-tracker/app.env` | `TRACKER_MODE=cloud`, `TRACKER_PUBLIC_HOST`, `TRACKER_DATA_DIR=/var/lib/switch-tracker`, `PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright`, `HOME=/var/lib/switch-tracker`, `PORT=4173` | `switch-tracker.service`, `switch-tracker-collect.service` |
| `/etc/switch-tracker/secret.env` | `TRACKER_ADMIN_TOKEN` (32+ random chars, e.g. `openssl rand -hex 32`) | `switch-tracker.service` only (stripped from worker env) |
| `/etc/switch-tracker/caddy.env` | `TRACKER_PUBLIC_HOST`, `TRACKER_ADMIN_TOKEN` (same value as `secret.env`), `ADMIN_USER`, `ADMIN_HASH` (single-quoted bcrypt) | `caddy.service` drop-in |
| `/etc/switch-tracker/backup.env` | `BACKUP_PAR_URL` (write-only OCI bucket PAR ending in `/o/`) | `switch-tracker-backup.service` |
| `/etc/switch-tracker/backup.pass` | Single-line GPG symmetric passphrase (`openssl rand -base64 33`) | `switch-tracker-backup.service` (`--passphrase-file`) |

---

## S0 — VM prerequisites (Ubuntu 24.04 aarch64)

Target host: Oracle Always Free `VM.Standard.A1.Flex` (2 OCPU / 12 GB, Canonical Ubuntu 24.04 Minimal `aarch64`, VCN ingress TCP `22`, `80`, `443`).

1. **Base packages, `uv`, and `tracker` user:**
   ```bash
   sudo -i
   export DEBIAN_FRONTEND=noninteractive
   apt update && apt full-upgrade -y
   apt install -y unattended-upgrades sqlite3 gpg curl git nano dnsutils iptables-persistent libatomic1
   curl -LsSf https://astral.sh/uv/install.sh | sh && install -m 755 ~/.local/bin/uv /usr/local/bin/uv
   useradd --system --home-dir /var/lib/switch-tracker --create-home --shell /usr/sbin/nologin tracker
   chmod 700 /var/lib/switch-tracker
   python3.12 --version && uv --version && ls /etc/iptables/
   reboot
   ```
2. **Checkout, hash-pinned Python environment, and browsers:**
   ```bash
   sudo -i
   git clone https://github.com/DestroKing/Switch-Games-and-Sale-Tracker /opt/switch-tracker
   cd /opt/switch-tracker
   uv pip compile pyproject.toml --universal --python-version 3.12 --generate-hashes --index-url https://pypi.org/simple -o deploy/cloud/requirements.txt
   # Verify 0 custom index lines: grep -c "^--" deploy/cloud/requirements.txt -> 0
   uv venv --python /usr/bin/python3.12 .venv
   VIRTUAL_ENV=.venv uv pip sync --require-hashes deploy/cloud/requirements.txt
   VIRTUAL_ENV=.venv uv pip install --no-deps .
   PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright .venv/bin/playwright install --with-deps chromium
   # ARM64 real Chrome (Playwright 1.6x does not install arm64 chrome directly):
   curl -fsSL https://dl.google.com/linux/linux_signing_key.pub | gpg --dearmor -o /usr/share/keyrings/google-chrome.gpg
   echo "deb [arch=arm64 signed-by=/usr/share/keyrings/google-chrome.gpg] https://dl.google.com/linux/chrome/deb/ stable main" > /etc/apt/sources.list.d/google-chrome.list
   apt update && apt install -y google-chrome-stable
   chmod -R a+rX /opt/switch-tracker /opt/ms-playwright
   sudo -u tracker env HOME=/var/lib/switch-tracker TRACKER_DATA_DIR=/var/lib/switch-tracker/s0 PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright /opt/switch-tracker/.venv/bin/python -m switch_tracker spike
   ```
   Confirm every `spike` check reports `PASS`. Commit `deploy/cloud/requirements.txt` from a personal machine when ready.

---

## C6 — Production install

1. **App install (after merging cloud changes to `main`):**
   ```bash
   cd /opt/switch-tracker && git fetch && git checkout <commit>
   VIRTUAL_ENV=.venv uv pip sync --require-hashes deploy/cloud/requirements.txt
   VIRTUAL_ENV=.venv uv pip install --no-deps .
   ```
2. **Caddy (>= 2.8):** Install from Caddy's official Debian/Ubuntu apt repository (`caddy version` >= 2.8).
3. **journald retention:** Set `SystemMaxUse=500M` in `/etc/systemd/journald.conf`, then `systemctl restart systemd-journald`.
4. **DNS:** Point `<your-host>` (e.g. DuckDNS A record) to `<VM-IP>` and confirm via `nslookup <your-host>`.
5. **Secrets and env files:**
   ```bash
   install -d -m 700 /etc/switch-tracker
   cp deploy/cloud/env/app.env.example /etc/switch-tracker/app.env
   cp deploy/cloud/env/secret.env.example /etc/switch-tracker/secret.env
   cp deploy/cloud/env/caddy.env.example /etc/switch-tracker/caddy.env
   cp deploy/cloud/env/backup.env.example /etc/switch-tracker/backup.env
   chmod 600 /etc/switch-tracker/*.env
   ```
   - Keep `PORT=4173` in `app.env` (matches Caddy's upstream `127.0.0.1:4173`).
   - Generate one shared admin token (`t=$(openssl rand -hex 32)`) and put the **exact same** `TRACKER_ADMIN_TOKEN` in both `secret.env` and `caddy.env`, then `unset t`.
   - Generate the admin password (`openssl rand -base64 33`, save in password manager), run `caddy hash-password` interactively, and store `ADMIN_HASH='...'` in **single quotes** in `caddy.env`.
   - Generate backup passphrase: `openssl rand -base64 33 > /etc/switch-tracker/backup.pass && chmod 600 /etc/switch-tracker/backup.pass` (save in password manager — backups cannot be decrypted without it).
6. **Off-server backup bucket (OCI Object Storage):**
   - Create private Standard-tier bucket `switch-tracker-backups` with a 30-day object lifecycle deletion rule.
   - Create a **write-only** bucket pre-authenticated request (listing disabled, 1-year expiry; set a renewal reminder).
   - Set `BACKUP_PAR_URL` (must end with `/o/`) in `/etc/switch-tracker/backup.env`.
7. **Firewall & egress rules:**
   - Open inbound TCP `80` and `443` in both the OCI VCN security list and `/etc/iptables/rules.v4`.
   - In `/etc/iptables/rules.v4`, add the `tracker` egress blocks **first in the `OUTPUT` chain** (directly after chain declarations and **before** Oracle's `-A OUTPUT -d 169.254.0.0/16 -j InstanceServices` jump; never delete Oracle's own iSCSI/metadata rules):
     ```
     -A OUTPUT -m owner --uid-owner tracker -d 169.254.0.0/16 -j REJECT
     -A OUTPUT -m owner --uid-owner tracker -d 10.0.0.0/8 -j REJECT
     -A OUTPUT -m owner --uid-owner tracker -d 172.16.0.0/12 -j REJECT
     -A OUTPUT -m owner --uid-owner tracker -d 192.168.0.0/16 -j REJECT
     -A OUTPUT -m owner --uid-owner tracker -d 100.64.0.0/10 -j REJECT
     ```
   - In `/etc/iptables/rules.v6`, add at top of `OUTPUT`:
     ```
     -A OUTPUT -m owner --uid-owner tracker -d fc00::/7 -j REJECT
     -A OUTPUT -m owner --uid-owner tracker -d fe80::/10 -j REJECT
     ```
   - Apply and verify:
     ```bash
     netfilter-persistent reload
     sudo -u tracker curl -m5 -s http://169.254.169.254/; echo $?   # non-zero
     sudo -u tracker curl -sI https://hobbyall.in | head -1         # HTTP status line
     ```
8. **SSH hardening:** Add `/etc/ssh/sshd_config.d/hardening.conf` with `PasswordAuthentication no` and `PermitRootLogin no`, then `systemctl reload ssh`.
9. **Install and validate systemd units & Caddy (do not enable timers yet):**
   ```bash
   cp deploy/cloud/*.service deploy/cloud/*.timer /etc/systemd/system/
   install -D -m 644 deploy/cloud/caddy-env.conf /etc/systemd/system/caddy.service.d/env.conf
   cp deploy/cloud/Caddyfile /etc/caddy/Caddyfile
   systemctl daemon-reload
   systemd-analyze verify /etc/systemd/system/switch-tracker*.service /etc/systemd/system/switch-tracker*.timer
   set -a; . /etc/switch-tracker/caddy.env; set +a; caddy validate --config /etc/caddy/Caddyfile
   ```

---

## C7 — Data migration (from Windows)

> **Never** run `python -m switch_tracker probe` in the cloud — datacenter IPs can trip Cloudflare 403s and disable working stores (`/actions/probe` is blocked in cloud mode).

1. **Export on Windows (dashboard closed / Idle):**
   - Pause Windows schedule (`START.bat schedule --off`), export `tracker.db` safely via `VACUUM INTO` (do **not** migrate `backups/`, `diagnostics/`, `run.lock`, `titledb_covers.json`, or `windowed.log`), then re-enable (`START.bat schedule --at <HH:MM>`):
     ```powershell
     mkdir $env:USERPROFILE\tracker-export
     uv run python -c "import sqlite3,os; s=os.path.expandvars(r'%LOCALAPPDATA%\switch-tracker'); d=os.path.expandvars(r'%USERPROFILE%\tracker-export'); sqlite3.connect(os.path.join(s,'tracker.db')).execute('VACUUM INTO ?', (os.path.join(d,'tracker.db'),))"
     ```
   - Copy existing config files into `tracker-export`: `stores.local.json`, `profiles.local.json`, `matches.local.json`, `watchlist.local.json`, `settings.json`.
   - Record row counts (`listing`, `price_point`, `game`, `run`, `run_store`, `fx_rate`, `game_redirect`) and `PRAGMA integrity_check` in `counts.txt`.
   - Transfer to VM: `scp -r $env:USERPROFILE\tracker-export ubuntu@<VM-IP>:/tmp/`
2. **Import on VM:**
   - Install each file with `install -o tracker -g tracker -m 600 <src> /var/lib/switch-tracker/`.
   - If `stores.local.json` was missing, create `{}` (`tracker:tracker`, `0600`).
   - In `/var/lib/switch-tracker/settings.json`, set `"headful": false`.
   - Validate `/var/lib/switch-tracker/stores.local.json` with `python3 -m json.tool /var/lib/switch-tracker/stores.local.json` (Play-Asia works on the VM when not bombarded repeatedly, so it does not need to be disabled).
   - Remove `/tmp/tracker-export`.
   - Verify `sudo -u tracker sqlite3 /var/lib/switch-tracker/tracker.db "PRAGMA integrity_check"` returns `ok` and all table counts match `counts.txt`.
3. **Start web app and Caddy:**
   ```bash
   systemctl enable --now switch-tracker && systemctl restart caddy
   journalctl -u switch-tracker -n 20
   ```
   Verify `https://<host>/` (public read-only view) and `https://<host>/admin/` (basic-auth prompt, full UI, watchlist).

---

## C8 — Confirmation run

1. Back up `/var/lib/switch-tracker/stores.local.json` to `/root/stores.local.json.bak`.
2. From `https://<host>/admin/`, trigger **Collect prices** and wait for completion:
   - Check `journalctl -u switch-tracker | grep "browser engine"` to confirm browser engine.
   - Browse `https://<host>/` from another device during the run (must not return `503`).
3. **Wedge & reaping test:**
   - Start a single-store browser collect, then kill only the worker: `kill -9 $(pgrep -f "switch_tracker collect --run-id")`. Starting a new admin action must succeed without `409`, and the old run must show `interrupted`.
   - Run `systemctl start --no-block switch-tracker-collect`, wait ~10 s, kill the `--run-id` worker the same way, and confirm `systemctl status switch-tracker-collect` becomes `inactive` within ~10 s.

---

## C9 — Go live

1. Enable timers:
   ```bash
   systemctl enable --now switch-tracker-collect.timer switch-tracker-backup.timer
   systemctl list-timers | grep switch
   ```
2. Verify first scheduled collection (no overdue banner on `/admin/`, new `backups/tracker-run*.db`) and first nightly backup (`.tar.gpg` in OCI bucket and `/var/lib/switch-tracker/offsite-backup.ok` updated).
3. Run external checks from another network:
   - `GET https://<host>/api/watchlist` -> `404`
   - `POST https://<host>/actions/collect` -> `403` (and `404` with `Origin: https://<host>`, even with spoofed `X-Tracker-Admin`)
   - `GET https://<host>/admin/` -> `401`
   - `POST https://<host>/admin/actions/covers` with `-u <user>:<pw>` (no `Origin`) -> `403`
   - `curl -s https://<host>/api/health | grep -c '"detail"'` -> `0`
   - `curl -s -D- -o /dev/null https://<host>/ | grep -ci "content-security-policy\|x-robots-tag"` -> `2`
   - `nmap -Pn <VM-IP>` shows only `22`, `80`, `443` open.
   - Browser devtools on `/` and `/admin/` show no unexpected 4xx or CSP errors (box-art thumbnails load via `img-src 'self' data: https:`).
4. After one stable week, add `Strict-Transport-Security "max-age=31536000"` to the `header` block in `/etc/caddy/Caddyfile` and run `systemctl restart caddy` (`reload` will not work with `admin off`).

---

## C10 — Operations & restore drill

### Restore drill (after go-live, then quarterly)
1. Download the newest `.tar.gpg` from OCI Object Storage, then decrypt and extract into a `tracker`-readable directory (never `/root`):
   ```bash
   install -d -o tracker -g tracker -m 700 /var/tmp/drill
   gpg --passphrase-file /etc/switch-tracker/backup.pass --batch --pinentry-mode loopback -d <file.tar.gpg> | tar -x -C /var/tmp/drill
   chown -R tracker: /var/tmp/drill
   sudo -u tracker sqlite3 /var/tmp/drill/<stamp>/tracker.db "PRAGMA integrity_check"
   ```
2. Boot a temporary local-mode server on port `4180` and verify `/api/summary`:
   ```bash
   sudo -u tracker env HOME=/var/lib/switch-tracker TRACKER_DATA_DIR=/var/tmp/drill/<stamp> PORT=4180 /opt/switch-tracker/.venv/bin/python -m switch_tracker serve --no-collect
   curl -s http://127.0.0.1:4180/api/summary
   ```
3. Stop the temporary server and delete `/var/tmp/drill`.

### Routine maintenance
- **Optional R3 monitoring (`healthchecks.io` dead-man's switch):** To get free email alerts if scheduled collection or nightly backup stops running, create checks on `healthchecks.io` and ping them on success from systemd (`ExecStartPost=/usr/bin/curl -fsS -m 10 --retry 3 ${HC_COLLECT_URL}` / `${HC_BACKUP_URL}`). Keep ping URLs in `/etc/switch-tracker/app.env` / `backup.env`, never in git.
- **Monthly:** Download the latest `.tar.gpg` to your PC; run `uvx pip-audit -r /opt/switch-tracker/deploy/cloud/requirements.txt`; inspect `journalctl -p warning --since -30d`; check OCI console for idle-reclaim notices.
- **Updating the app:** Wait until `/admin/` shows Idle, then:
  ```bash
  cd /opt/switch-tracker && git fetch && git checkout <commit>
  VIRTUAL_ENV=.venv uv pip sync --require-hashes deploy/cloud/requirements.txt
  VIRTUAL_ENV=.venv uv pip install --no-deps .
  systemctl restart switch-tracker
  ```
- **Yearly:** Rotate the OCI backup PAR URL, `ADMIN_HASH`, and `TRACKER_ADMIN_TOKEN` (in both `secret.env` and `caddy.env`), then restart `caddy` and `switch-tracker`.
- **If the VM is reclaimed:** Provision a new instance (S0 + C6), restore the latest `.tar.gpg` backup in place of C7, run C8, and enable the timers.
