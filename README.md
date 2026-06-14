# Backup Coalescer

Backup Coalescer is a small self-hosted web app for turning many homelab backup
notifications into one coherent status view and one grouped alert stream.

It was built around this kind of chain:

```text
PVE host 1 vzdump
PVE host 2 vzdump
        |
        v
Proxmox Backup Server wakes at 02:55 and receives backups
        |
        v
PBS verify/prune/GC and PBS -> NAS rsync before 04:00
        |
        v
NAS -> remote OMV over Tailscale around 12:00
```

It also monitors app backups such as Nextcloud and Immich, disk/free-space
checks, freshness markers, and remote reachability checks.

## Features

- Docker Compose deployment for an Ubuntu server.
- Simple username/password web UI.
- SQLite storage with 30-day retention by default.
- UI-editable jobs, deadlines, regex match rules, dependencies, and grace
  periods.
- YAML export/import for configuration backup and bulk editing.
- Healthchecks-style push endpoints:
  - `/api/ping/<job>/start`
  - `/api/ping/<job>/success`
  - `/api/ping/<job>/fail`
- Gotify-compatible receive endpoint:
  - `/api/gotify/message`
  - `/message`
- Optional Gotify polling, so Proxmox-native Gotify notifications can stay in
  place while the coalescer imports them.
- Gotify output for consolidated alerts.
- Grouped incident notifications.
- Recovery notifications.
- Daily "all backups OK" summary.
- Dependency suppression, so if PBS never boots you do not get a flood of
  downstream "rsync missed" alerts.
- Stores full messages/logs for failed jobs when scripts POST their log output.

## Quick start

```bash
cp .env.example .env
```

Edit `.env`:

```env
ADMIN_USERNAME=admin
ADMIN_PASSWORD=use-a-real-password
SECRET_KEY=generate-a-long-random-value
API_TOKEN=generate-another-long-random-value

GOTIFY_OUT_URL=http://10.0.0.122:80
GOTIFY_OUT_TOKEN=your-gotify-application-token

# Optional, for importing existing Gotify messages from Proxmox.
GOTIFY_POLL_ENABLED=1
GOTIFY_POLL_TOKEN=your-gotify-client-token
```

Start it:

```bash
docker compose up -d --build
```

Open:

```text
http://<ubuntu-server-lan-ip>:8080
```

Default credentials are `admin` / `changeme` only if you did not change them.
Change them before real use.

## Recommended first configuration

The app seeds editable defaults for:

- `pve-debian-vzdump`
- `pve-omv-vzdump`
- `pbs-boot`
- `pbs-receive`
- `pbs-verify`
- `pbs-prune-gc`
- `pbs-to-nas-rsync`
- `nas-to-remote-omv-rsync`
- `nextcloud-backup`
- `immich-backup`
- `nas-health`
- `pbs-health`
- `remote-omv-health`
- `remote-omv-tailscale`

Go to **Jobs** and tune deadlines after watching a few real runs. The seeded
defaults use `Australia/Melbourne`, a 03:00 backup window, and grace periods
rather than fixed runtime assumptions.

## Gotify integration options

### Option A: poll existing Gotify messages

This is the least disruptive path for Proxmox-native Gotify notifications.

1. In Gotify, create a **client token** that can read messages.
2. In Backup Coalescer settings:
   - `gotify_poll_enabled=1`
   - `gotify_poll_url=http://10.0.0.122:80`
   - `gotify_poll_token=<client token>`
3. Keep Proxmox sending to Gotify as it does now.

The default regexes match examples like:

```text
proxmox-debian.local: backup successful
proxmoxOMV.local: backup successful
```

### Option B: send directly to Backup Coalescer

For custom scripts, use the push API:

```bash
curl -fsS "http://<monitor>:8080/api/ping/nextcloud-backup/start?token=<api-token>"

if ./backup-nextcloud.sh; then
  curl -fsS "http://<monitor>:8080/api/ping/nextcloud-backup/success?token=<api-token>"
else
  curl -fsS "http://<monitor>:8080/api/ping/nextcloud-backup/fail?token=<api-token>"
fi
```

To POST full logs:

```bash
curl -fsS -X POST \
  "http://<monitor>:8080/api/ping/immich-backup/fail?token=<api-token>" \
  --data-binary @/var/log/immich-backup.log
```

### Option C: Gotify-compatible endpoint

If a script already builds Gotify-style payloads, point it at:

```text
http://<monitor>:8080/message?token=<api-token>
```

Payload:

```json
{
  "title": "nextcloud backup successful",
  "message": "uploaded database and files",
  "priority": 5
}
```

## Rsync wrapper

Copy `scripts/rsync-with-coalescer.sh` to the host running rsync, for example:

```bash
sudo install -m 0755 scripts/rsync-with-coalescer.sh /usr/local/bin/
```

Create `/etc/backup-coalescer.env`:

```env
BACKUP_COALESCER_URL=http://<ubuntu-server-lan-ip>:8080
BACKUP_COALESCER_TOKEN=<api-token>
```

Example PBS-to-NAS job:

```bash
set -a
. /etc/backup-coalescer.env
set +a

/usr/local/bin/rsync-with-coalescer.sh \
  pbs-to-nas-rsync \
  /mnt/datastore/ \
  /mnt/nas/pbs-datastore/
```

Example NAS-to-remote-OMV job:

```bash
set -a
. /etc/backup-coalescer.env
set +a

/usr/local/bin/rsync-with-coalescer.sh \
  nas-to-remote-omv-rsync \
  /srv/backups/ \
  remote-omv:/srv/backups/
```

The wrapper sends:

- a `start` ping before rsync,
- a `success` ping with the rsync stats log on success,
- a `fail` ping with the full rsync output on failure.

## PBS boot heartbeat

Copy helpers onto the PBS host:

```bash
sudo install -m 0755 scripts/backup-ping.sh /usr/local/bin/
sudo install -m 0644 scripts/pbs-boot-heartbeat.service /etc/systemd/system/
sudoedit /etc/backup-coalescer.env
```

`/etc/backup-coalescer.env`:

```env
BACKUP_COALESCER_URL=http://<ubuntu-server-lan-ip>:8080
BACKUP_COALESCER_TOKEN=<api-token>
```

Enable:

```bash
sudo systemctl daemon-reload
sudo systemctl enable pbs-boot-heartbeat.service
```

On the next boot, PBS will report `pbs-boot` as successful.

## Freshness marker checks

After a sync finishes, write a marker on the destination:

```bash
date -Is > /path/to/backup/.last-successful-sync
```

Then schedule:

```bash
/usr/local/bin/freshness-check.sh nas-to-remote-omv-rsync /path/to/backup/.last-successful-sync 129600
```

`129600` seconds is 36 hours. This catches "job reported success, but the
destination is stale" situations.

## Tailscale reachability

Schedule from the NAS or Ubuntu server:

```bash
/usr/local/bin/remote-reachability-check.sh remote-omv-tailscale <remote-omv-tailscale-ip>
```

Or check a TCP port:

```bash
/usr/local/bin/remote-reachability-check.sh remote-omv-tailscale <remote-omv-tailscale-ip> 22
```

## Health and free-space checks

The app does not SSH into hosts. Instead, run small local checks from each
machine and push success/failure to the matching job.

Example free-space check:

```bash
#!/usr/bin/env bash
set -euo pipefail
. /etc/backup-coalescer.env

job="nas-health"
threshold=85
usage="$(df -P /srv/backups | awk 'NR==2 {gsub("%", "", $5); print $5}')"
log="$(mktemp)"
trap 'rm -f "$log"' EXIT

df -h /srv/backups > "$log"

if (( usage < threshold )); then
  curl -fsS -X POST "${BACKUP_COALESCER_URL}/api/ping/${job}/success?token=${BACKUP_COALESCER_TOKEN}" --data-binary "@${log}"
else
  curl -fsS -X POST "${BACKUP_COALESCER_URL}/api/ping/${job}/fail?token=${BACKUP_COALESCER_TOKEN}" --data-binary "@${log}"
  exit 1
fi
```

For SMART, you can use the same pattern around `smartctl -H /dev/sdX`.

## Notification behavior

- Missed jobs alert after their expected time plus grace period.
- Explicit failure events alert after the grouping window.
- Multiple failures inside the grouping window become one Gotify message.
- Dependencies suppress downstream noise.
- Recoveries generate a grouped recovery message.
- If everything is OK, one daily summary is sent at `daily_summary_time`.

## API reference

All API endpoints require either:

```text
?token=<api-token>
```

or:

```text
X-Backup-Coalescer-Token: <api-token>
```

Endpoints:

```text
GET/POST /api/ping/<job-slug>
GET/POST /api/ping/<job-slug>/start
GET/POST /api/ping/<job-slug>/success
GET/POST /api/ping/<job-slug>/fail
POST     /api/gotify/message
POST     /message
GET      /api/status
GET      /healthz
```

## YAML backup

From the UI:

- **Settings -> Download YAML**
- **Settings -> Paste YAML -> Import YAML**

The example file is at `examples/config.example.yaml`.

## Native systemd option

Docker Compose is the recommended deployment, but a native unit is included at:

```text
packaging/systemd/backup-coalescer.service
```

Use it only if you install the Python dependencies into
`/opt/backup-coalescer/.venv`.
