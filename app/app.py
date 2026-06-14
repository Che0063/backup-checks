from __future__ import annotations

import functools
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import requests
import yaml
from flask import (
    Flask,
    Response,
    flash,
    jsonify,
    redirect,
    render_template_string,
    request,
    session,
    url_for,
)


APP_NAME = "Backup Coalescer"
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
DB_PATH = Path(os.environ.get("DATABASE_PATH", DATA_DIR / "backup-coalescer.sqlite3"))
DEFAULT_TIMEZONE = os.environ.get("APP_TIMEZONE", "Australia/Melbourne")
DEFAULT_RETENTION_DAYS = int(os.environ.get("RETENTION_DAYS", "30"))
DEFAULT_SUCCESS_REGEX = r"(?i)\b(success|successful|succeeded|ok|completed)\b"
DEFAULT_FAILURE_REGEX = r"(?i)\b(fail|failed|failure|error|critical|exit [1-9])\b"


SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    group_name TEXT NOT NULL DEFAULT 'Backups',
    enabled INTEGER NOT NULL DEFAULT 1,
    expected_time TEXT,
    timezone TEXT NOT NULL DEFAULT 'Australia/Melbourne',
    grace_minutes INTEGER NOT NULL DEFAULT 30,
    stale_after_minutes INTEGER,
    depends_on TEXT,
    title_regex TEXT,
    message_regex TEXT,
    success_regex TEXT NOT NULL DEFAULT '(?i)\\b(success|successful|succeeded|ok|completed)\\b',
    failure_regex TEXT NOT NULL DEFAULT '(?i)\\b(fail|failed|failure|error|critical|exit [1-9])\\b',
    suppress_downstream INTEGER NOT NULL DEFAULT 1,
    notify_on_success INTEGER NOT NULL DEFAULT 0,
    collect_logs INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER,
    source TEXT NOT NULL,
    action TEXT NOT NULL,
    status TEXT NOT NULL,
    title TEXT,
    message TEXT,
    raw_json TEXT,
    external_id TEXT UNIQUE,
    created_at TEXT NOT NULL,
    FOREIGN KEY(job_id) REFERENCES jobs(id)
);

CREATE INDEX IF NOT EXISTS idx_events_job_created ON events(job_id, created_at);
CREATE INDEX IF NOT EXISTS idx_events_status_created ON events(status, created_at);

CREATE TABLE IF NOT EXISTS incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    resolved_at TEXT,
    notification_sent_at TEXT,
    recovery_sent_at TEXT,
    FOREIGN KEY(job_id) REFERENCES jobs(id)
);

CREATE INDEX IF NOT EXISTS idx_incidents_open ON incidents(resolved_at, notification_sent_at);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 5,
    created_at TEXT NOT NULL,
    sent_at TEXT,
    error TEXT
);
"""


DEFAULT_SETTINGS = {
    "app_timezone": DEFAULT_TIMEZONE,
    "retention_days": str(DEFAULT_RETENTION_DAYS),
    "alert_group_seconds": os.environ.get("ALERT_GROUP_SECONDS", "600"),
    "daily_summary_time": os.environ.get("DAILY_SUMMARY_TIME", "18:00"),
    "daily_summary_enabled": os.environ.get("DAILY_SUMMARY_ENABLED", "1"),
    "gotify_out_url": os.environ.get("GOTIFY_OUT_URL", "http://10.0.0.122:80"),
    "gotify_out_token": os.environ.get("GOTIFY_OUT_TOKEN", ""),
    "gotify_poll_enabled": os.environ.get("GOTIFY_POLL_ENABLED", "0"),
    "gotify_poll_url": os.environ.get("GOTIFY_POLL_URL", "http://10.0.0.122:80"),
    "gotify_poll_token": os.environ.get("GOTIFY_POLL_TOKEN", ""),
    "gotify_poll_limit": os.environ.get("GOTIFY_POLL_LIMIT", "50"),
    "api_token": os.environ.get("API_TOKEN", secrets.token_urlsafe(24)),
}


DEFAULT_JOBS = [
    {
        "slug": "pve-debian-vzdump",
        "name": "Proxmox Debian host vzdump",
        "group_name": "Proxmox",
        "expected_time": "03:45",
        "grace_minutes": 45,
        "title_regex": r"(?i)(proxmox-debian|proxmox[- ]debian|10\.0\.0\.97)",
        "message_regex": r"(?i)Details\s*=+",
    },
    {
        "slug": "pve-omv-vzdump",
        "name": "Proxmox OMV host vzdump",
        "group_name": "Proxmox",
        "expected_time": "03:45",
        "grace_minutes": 45,
        "title_regex": r"(?i)(proxmoxOMV|proxmox[- ]omv|10\.0\.0\.98)",
        "message_regex": r"(?i)Details\s*=+",
    },
    {
        "slug": "pbs-boot",
        "name": "PBS wake and boot heartbeat",
        "group_name": "PBS",
        "expected_time": "03:10",
        "grace_minutes": 10,
        "success_regex": r"(?i)\b(boot|online|started|success|ok)\b",
    },
    {
        "slug": "pbs-receive",
        "name": "PBS received new PVE backups",
        "group_name": "PBS",
        "expected_time": "04:00",
        "grace_minutes": 20,
        "depends_on": "pbs-boot",
        "success_regex": r"(?i)\b(received|snapshot|backup successful|success|ok)\b",
    },
    {
        "slug": "pbs-verify",
        "name": "PBS datastore verify",
        "group_name": "PBS",
        "expected_time": "05:30",
        "grace_minutes": 90,
        "depends_on": "pbs-receive",
    },
    {
        "slug": "pbs-prune-gc",
        "name": "PBS prune and garbage collection",
        "group_name": "PBS",
        "expected_time": "05:45",
        "grace_minutes": 90,
        "depends_on": "pbs-receive",
    },
    {
        "slug": "pbs-to-nas-rsync",
        "name": "PBS datastore rsync to NAS",
        "group_name": "Local copy",
        "expected_time": "04:00",
        "grace_minutes": 30,
        "depends_on": "pbs-receive",
        "title_regex": r"(?i)(pbs.*nas|nas.*pbs|rsync)",
        "message_regex": r"(?i)(pbs|datastore|backup).*rsync",
    },
    {
        "slug": "nas-to-remote-omv-rsync",
        "name": "NAS rsync to remote OMV",
        "group_name": "Offsite",
        "expected_time": "13:30",
        "grace_minutes": 90,
        "depends_on": "pbs-to-nas-rsync",
        "title_regex": r"(?i)(offsite|remote.*omv|parents|parent|tailscale)",
    },
    {
        "slug": "nextcloud-backup",
        "name": "Nextcloud backup",
        "group_name": "Apps",
        "expected_time": "04:30",
        "grace_minutes": 90,
        "title_regex": r"(?i)nextcloud",
    },
    {
        "slug": "immich-backup",
        "name": "Immich backup",
        "group_name": "Apps",
        "expected_time": "04:30",
        "grace_minutes": 90,
        "title_regex": r"(?i)immich",
    },
    {
        "slug": "nas-health",
        "name": "NAS disk health and free space",
        "group_name": "Health",
        "expected_time": "08:00",
        "grace_minutes": 120,
        "title_regex": r"(?i)(nas.*health|smart|disk|space)",
    },
    {
        "slug": "pbs-health",
        "name": "PBS disk health and free space",
        "group_name": "Health",
        "expected_time": "08:00",
        "grace_minutes": 120,
        "title_regex": r"(?i)(pbs.*health|smart|disk|space)",
    },
    {
        "slug": "remote-omv-health",
        "name": "Remote OMV disk health and free space",
        "group_name": "Health",
        "expected_time": "14:00",
        "grace_minutes": 120,
        "title_regex": r"(?i)(remote.*omv.*health|offsite.*health|smart|disk|space)",
    },
    {
        "slug": "remote-omv-tailscale",
        "name": "Tailscale reachability to remote OMV",
        "group_name": "Health",
        "expected_time": "12:15",
        "grace_minutes": 30,
        "title_regex": r"(?i)(tailscale|remote.*omv.*reachable)",
    },
]


app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", secrets.token_urlsafe(32))
app.config["JSON_SORT_KEYS"] = False


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(dt: datetime | None = None) -> str:
    return (dt or utcnow()).astimezone(timezone.utc).isoformat()


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def get_db() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_db() as conn:
        conn.executescript(SCHEMA)
        for key, value in DEFAULT_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)",
                (key, value),
            )
        existing = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        if existing == 0:
            now = iso()
            for job in DEFAULT_JOBS:
                insert_job(conn, job | {"timezone": DEFAULT_TIMEZONE}, now=now)
        conn.commit()


def insert_job(conn: sqlite3.Connection, data: dict[str, Any], now: str | None = None) -> None:
    now = now or iso()
    fields = {
        "slug": "",
        "name": "",
        "group_name": "Backups",
        "enabled": 1,
        "expected_time": None,
        "timezone": DEFAULT_TIMEZONE,
        "grace_minutes": 30,
        "stale_after_minutes": None,
        "depends_on": None,
        "title_regex": None,
        "message_regex": None,
        "success_regex": DEFAULT_SUCCESS_REGEX,
        "failure_regex": DEFAULT_FAILURE_REGEX,
        "suppress_downstream": 1,
        "notify_on_success": 0,
        "collect_logs": 1,
        "created_at": now,
        "updated_at": now,
    }
    fields.update({k: v for k, v in data.items() if k in fields})
    columns = ", ".join(fields.keys())
    placeholders = ", ".join(["?"] * len(fields))
    conn.execute(
        f"INSERT INTO jobs({columns}) VALUES ({placeholders})",
        tuple(fields.values()),
    )


def settings_dict(conn: sqlite3.Connection | None = None) -> dict[str, str]:
    own = conn is None
    conn = conn or get_db()
    try:
        return {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM settings")}
    finally:
        if own:
            conn.close()


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO settings(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def bool_value(value: Any) -> bool:
    return str(value).lower() in {"1", "true", "yes", "on"}


def require_ui_login(handler):
    @functools.wraps(handler)
    def wrapper(*args, **kwargs):
        if session.get("authenticated"):
            return handler(*args, **kwargs)
        return redirect(url_for("login", next=request.path))

    return wrapper


def valid_api_token(conn: sqlite3.Connection) -> bool:
    token = request.headers.get("X-Backup-Coalescer-Token") or request.args.get("token")
    return secrets.compare_digest(token or "", settings_dict(conn).get("api_token", ""))


def require_api_token(handler):
    @functools.wraps(handler)
    def wrapper(*args, **kwargs):
        with get_db() as conn:
            if not valid_api_token(conn):
                return jsonify({"error": "missing or invalid API token"}), 401
        return handler(*args, **kwargs)

    return wrapper


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row else None


def all_jobs(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM jobs ORDER BY group_name, name"))


def match_job(conn: sqlite3.Connection, title: str, message: str) -> sqlite3.Row | None:
    candidates = all_jobs(conn)
    blob = f"{title}\n{message}"
    for job in candidates:
        if not job["enabled"]:
            continue
        title_ok = True
        message_ok = True
        try:
            if job["title_regex"]:
                title_ok = bool(re.search(job["title_regex"], title))
            if job["message_regex"]:
                message_ok = bool(re.search(job["message_regex"], message))
        except re.error:
            continue
        if (job["title_regex"] or job["message_regex"]) and title_ok and message_ok:
            return job
        if job["slug"].lower() in blob.lower():
            return job
    return None


def classify_status(job: sqlite3.Row | None, action: str, title: str, message: str) -> str:
    if action in {"start", "running"}:
        return "running"
    if action in {"fail", "failure", "failed"}:
        return "failure"
    if action in {"success", "ok", "complete", "completed"}:
        return "success"
    blob = f"{title}\n{message}"
    failure_regex = job["failure_regex"] if job else DEFAULT_FAILURE_REGEX
    success_regex = job["success_regex"] if job else DEFAULT_SUCCESS_REGEX
    try:
        if failure_regex and re.search(failure_regex, blob):
            return "failure"
        if success_regex and re.search(success_regex, blob):
            return "success"
    except re.error:
        pass
    return "info"


def record_event(
    conn: sqlite3.Connection,
    *,
    job: sqlite3.Row | None,
    source: str,
    action: str,
    status: str,
    title: str,
    message: str,
    raw: dict[str, Any] | None = None,
    external_id: str | None = None,
) -> int | None:
    try:
        cur = conn.execute(
            """
            INSERT INTO events(job_id, source, action, status, title, message, raw_json, external_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job["id"] if job else None,
                source,
                action,
                status,
                title,
                message,
                json.dumps(raw or {}, sort_keys=True),
                external_id,
                iso(),
            ),
        )
        return int(cur.lastrowid)
    except sqlite3.IntegrityError:
        return None


def local_now(tz_name: str) -> datetime:
    return utcnow().astimezone(ZoneInfo(tz_name or DEFAULT_TIMEZONE))


def parse_local_time(value: str | None) -> dt_time | None:
    if not value:
        return None
    hours, minutes = value.split(":", 1)
    return dt_time(int(hours), int(minutes))


def deadline_for(job: sqlite3.Row, now_local: datetime | None = None) -> datetime | None:
    expected = parse_local_time(job["expected_time"])
    if not expected:
        return None
    now_local = now_local or local_now(job["timezone"])
    local_deadline = datetime.combine(now_local.date(), expected, tzinfo=now_local.tzinfo)
    local_deadline += timedelta(minutes=int(job["grace_minutes"] or 0))
    return local_deadline.astimezone(timezone.utc)


def window_start_for(job: sqlite3.Row, deadline: datetime) -> datetime:
    return deadline - timedelta(hours=24)


def latest_event(
    conn: sqlite3.Connection,
    job_id: int,
    statuses: tuple[str, ...] | None = None,
    since: datetime | None = None,
) -> sqlite3.Row | None:
    sql = "SELECT * FROM events WHERE job_id = ?"
    params: list[Any] = [job_id]
    if statuses:
        placeholders = ", ".join(["?"] * len(statuses))
        sql += f" AND status IN ({placeholders})"
        params.extend(statuses)
    if since:
        sql += " AND created_at >= ?"
        params.append(iso(since))
    sql += " ORDER BY created_at DESC LIMIT 1"
    return conn.execute(sql, params).fetchone()


def unresolved_incident(conn: sqlite3.Connection, job_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM incidents WHERE job_id = ? AND resolved_at IS NULL ORDER BY id DESC LIMIT 1",
        (job_id,),
    ).fetchone()


def dependency_blocked(conn: sqlite3.Connection, job: sqlite3.Row) -> sqlite3.Row | None:
    depends_on = job["depends_on"]
    if not depends_on:
        return None
    parent = conn.execute("SELECT * FROM jobs WHERE slug = ?", (depends_on,)).fetchone()
    if not parent:
        return None
    incident = unresolved_incident(conn, int(parent["id"]))
    if incident and bool_value(job["suppress_downstream"]):
        return parent
    return dependency_blocked(conn, parent)


def open_or_update_incident(conn: sqlite3.Connection, job: sqlite3.Row, status: str, reason: str) -> None:
    existing = unresolved_incident(conn, int(job["id"]))
    now = iso()
    if existing:
        conn.execute(
            "UPDATE incidents SET status = ?, reason = ?, last_seen_at = ? WHERE id = ?",
            (status, reason, now, existing["id"]),
        )
    else:
        conn.execute(
            """
            INSERT INTO incidents(job_id, status, reason, first_seen_at, last_seen_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (job["id"], status, reason, now, now),
        )


def resolve_incident(conn: sqlite3.Connection, job: sqlite3.Row) -> None:
    existing = unresolved_incident(conn, int(job["id"]))
    if existing:
        conn.execute(
            "UPDATE incidents SET resolved_at = ? WHERE id = ?",
            (iso(), existing["id"]),
        )


def evaluate_jobs(conn: sqlite3.Connection) -> None:
    now = utcnow()
    for job in all_jobs(conn):
        if not job["enabled"]:
            continue

        if dependency_blocked(conn, job):
            continue

        deadline = deadline_for(job)
        window_start = window_start_for(job, deadline) if deadline else None
        last_success = latest_event(conn, int(job["id"]), ("success",), window_start)
        last_failure = latest_event(conn, int(job["id"]), ("failure",), window_start)

        if last_failure and (not last_success or last_failure["created_at"] > last_success["created_at"]):
            open_or_update_incident(
                conn,
                job,
                "failure",
                f"Latest event is a failure: {last_failure['title'] or last_failure['message'] or 'no details'}",
            )
            continue

        if deadline and now > deadline and not last_success:
            open_or_update_incident(
                conn,
                job,
                "missed",
                f"No success was recorded by {deadline.astimezone(ZoneInfo(job['timezone'])).strftime('%Y-%m-%d %H:%M %Z')}",
            )
            continue

        stale_after = job["stale_after_minutes"]
        if stale_after:
            latest_success_any = latest_event(conn, int(job["id"]), ("success",))
            if not latest_success_any:
                open_or_update_incident(conn, job, "stale", "No successful event has ever been recorded")
                continue
            last_success_at = parse_iso(latest_success_any["created_at"])
            if last_success_at and now - last_success_at > timedelta(minutes=int(stale_after)):
                open_or_update_incident(
                    conn,
                    job,
                    "stale",
                    f"Last success was at {last_success_at.isoformat()}",
                )
                continue

        resolve_incident(conn, job)


def build_incident_digest(conn: sqlite3.Connection, incidents: list[sqlite3.Row]) -> str:
    lines = ["Abnormal backup state detected:", ""]
    groups: dict[str, list[sqlite3.Row]] = {}
    for incident in incidents:
        groups.setdefault(incident["group_name"], []).append(incident)
    for group, rows in groups.items():
        lines.append(f"{group}:")
        for row in rows:
            lines.append(f"- {row['name']}: {row['status']} - {row['reason']}")
        lines.append("")

    ok_rows = conn.execute(
        """
        SELECT j.name, j.group_name, MAX(e.created_at) AS last_success
        FROM jobs j
        LEFT JOIN events e ON e.job_id = j.id AND e.status = 'success'
        WHERE j.enabled = 1
        GROUP BY j.id
        ORDER BY j.group_name, j.name
        """
    ).fetchall()
    lines.append("Last known successful checkpoints:")
    for row in ok_rows:
        lines.append(f"- {row['name']}: {row['last_success'] or 'never'}")
    return "\n".join(lines).strip()


def create_notification(conn: sqlite3.Connection, kind: str, status: str, title: str, message: str, priority: int) -> int:
    cur = conn.execute(
        """
        INSERT INTO notifications(kind, status, title, message, priority, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (kind, status, title, message, priority, iso()),
    )
    return int(cur.lastrowid)


def send_gotify(conn: sqlite3.Connection, notification_id: int) -> None:
    settings = settings_dict(conn)
    url = settings.get("gotify_out_url", "").rstrip("/")
    token = settings.get("gotify_out_token", "")
    notification = conn.execute("SELECT * FROM notifications WHERE id = ?", (notification_id,)).fetchone()
    if not notification:
        return
    if not url or not token:
        conn.execute(
            "UPDATE notifications SET error = ? WHERE id = ?",
            ("Gotify output URL/token is not configured", notification_id),
        )
        return

    try:
        endpoint = f"{url}/message"
        response = requests.post(
            endpoint,
            params={"token": token},
            json={
                "title": notification["title"],
                "message": notification["message"],
                "priority": int(notification["priority"]),
            },
            timeout=15,
        )
        response.raise_for_status()
        conn.execute(
            "UPDATE notifications SET sent_at = ?, status = 'sent', error = NULL WHERE id = ?",
            (iso(), notification_id),
        )
    except requests.RequestException as exc:
        conn.execute(
            "UPDATE notifications SET error = ? WHERE id = ?",
            (str(exc), notification_id),
        )


def process_notifications(conn: sqlite3.Connection) -> None:
    settings = settings_dict(conn)
    group_seconds = int(settings.get("alert_group_seconds", "600") or 600)
    cutoff = iso(utcnow() - timedelta(seconds=group_seconds))
    incidents = conn.execute(
        """
        SELECT i.*, j.name, j.group_name
        FROM incidents i
        JOIN jobs j ON j.id = i.job_id
        WHERE i.resolved_at IS NULL
          AND i.notification_sent_at IS NULL
          AND i.first_seen_at <= ?
        ORDER BY j.group_name, j.name
        """,
        (cutoff,),
    ).fetchall()
    if incidents:
        title = f"{len(incidents)} backup issue{'s' if len(incidents) != 1 else ''}"
        message = build_incident_digest(conn, incidents)
        notification_id = create_notification(conn, "incident", "pending", title, message, 8)
        send_gotify(conn, notification_id)
        now = iso()
        for incident in incidents:
            conn.execute(
                "UPDATE incidents SET notification_sent_at = ? WHERE id = ?",
                (now, incident["id"]),
            )

    recovered = conn.execute(
        """
        SELECT i.*, j.name, j.group_name
        FROM incidents i
        JOIN jobs j ON j.id = i.job_id
        WHERE i.resolved_at IS NOT NULL
          AND i.notification_sent_at IS NOT NULL
          AND i.recovery_sent_at IS NULL
        ORDER BY i.resolved_at
        """
    ).fetchall()
    if recovered:
        lines = ["Recovered backup checks:", ""]
        for row in recovered:
            lines.append(f"- {row['name']}: recovered at {row['resolved_at']}")
        notification_id = create_notification(
            conn,
            "recovery",
            "pending",
            f"{len(recovered)} backup check{'s' if len(recovered) != 1 else ''} recovered",
            "\n".join(lines),
            5,
        )
        send_gotify(conn, notification_id)
        now = iso()
        for row in recovered:
            conn.execute("UPDATE incidents SET recovery_sent_at = ? WHERE id = ?", (now, row["id"]))


def maybe_send_daily_summary(conn: sqlite3.Connection) -> None:
    settings = settings_dict(conn)
    if not bool_value(settings.get("daily_summary_enabled", "1")):
        return
    tz_name = settings.get("app_timezone", DEFAULT_TIMEZONE)
    now_local = local_now(tz_name)
    summary_time = parse_local_time(settings.get("daily_summary_time", "18:00"))
    if not summary_time:
        return
    due = datetime.combine(now_local.date(), summary_time, tzinfo=now_local.tzinfo)
    if now_local < due or now_local - due > timedelta(minutes=5):
        return
    key = f"daily_summary_sent_{now_local.date().isoformat()}"
    if settings.get(key):
        return

    open_rows = conn.execute(
        """
        SELECT i.*, j.name, j.group_name
        FROM incidents i
        JOIN jobs j ON j.id = i.job_id
        WHERE i.resolved_at IS NULL
        ORDER BY j.group_name, j.name
        """
    ).fetchall()
    jobs = all_jobs(conn)
    lines = []
    if open_rows:
        title = f"Backup summary: {len(open_rows)} issue{'s' if len(open_rows) != 1 else ''}"
        lines.append("Open issues:")
        for row in open_rows:
            lines.append(f"- {row['name']}: {row['status']} - {row['reason']}")
        priority = 7
    else:
        title = "Backup summary: all checks OK"
        lines.append("All monitored backup checks are currently OK.")
        priority = 3
    lines.append("")
    lines.append("Last successes:")
    for job in jobs:
        last_success = latest_event(conn, int(job["id"]), ("success",))
        lines.append(f"- {job['name']}: {last_success['created_at'] if last_success else 'never'}")

    notification_id = create_notification(conn, "daily-summary", "pending", title, "\n".join(lines), priority)
    send_gotify(conn, notification_id)
    set_setting(conn, key, iso())


def prune_old_events(conn: sqlite3.Connection) -> None:
    days = int(settings_dict(conn).get("retention_days", str(DEFAULT_RETENTION_DAYS)))
    cutoff = iso(utcnow() - timedelta(days=days))
    conn.execute("DELETE FROM events WHERE created_at < ?", (cutoff,))
    conn.execute("DELETE FROM notifications WHERE created_at < ?", (cutoff,))
    conn.execute(
        "DELETE FROM incidents WHERE resolved_at IS NOT NULL AND resolved_at < ?",
        (cutoff,),
    )


def poll_gotify_once(conn: sqlite3.Connection) -> int:
    settings = settings_dict(conn)
    if not bool_value(settings.get("gotify_poll_enabled", "0")):
        return 0
    base_url = settings.get("gotify_poll_url", "").rstrip("/")
    token = settings.get("gotify_poll_token", "")
    limit = int(settings.get("gotify_poll_limit", "50") or 50)
    if not base_url or not token:
        return 0

    response = requests.get(
        f"{base_url}/message",
        params={"token": token, "limit": limit},
        timeout=15,
    )
    response.raise_for_status()
    payload = response.json()
    messages = payload.get("messages", payload if isinstance(payload, list) else [])
    inserted = 0
    for item in reversed(messages):
        title = str(item.get("title") or "")
        message = str(item.get("message") or "")
        external_id = f"gotify:{item.get('id')}"
        job = match_job(conn, title, message)
        action = "message"
        status = classify_status(job, action, title, message)
        event_id = record_event(
            conn,
            job=job,
            source="gotify-poll",
            action=action,
            status=status,
            title=title,
            message=message,
            raw=item,
            external_id=external_id,
        )
        if event_id:
            inserted += 1
    return inserted


def background_loop() -> None:
    while True:
        try:
            with get_db() as conn:
                poll_gotify_once(conn)
                evaluate_jobs(conn)
                process_notifications(conn)
                maybe_send_daily_summary(conn)
                prune_old_events(conn)
                conn.commit()
        except Exception as exc:  # pragma: no cover - keep daemon alive in production
            print(f"background loop error: {exc}", flush=True)
        time.sleep(60)


def status_for_job(conn: sqlite3.Connection, job: sqlite3.Row) -> dict[str, Any]:
    incident = unresolved_incident(conn, int(job["id"]))
    last_success = latest_event(conn, int(job["id"]), ("success",))
    last_event = latest_event(conn, int(job["id"]))
    parent = dependency_blocked(conn, job)
    if incident:
        state = incident["status"]
    elif parent:
        state = "blocked"
    elif last_event and last_event["status"] == "running" and (
        not last_success or last_event["created_at"] > last_success["created_at"]
    ):
        state = "running"
    else:
        state = "ok"
    next_deadline = deadline_for(job)
    if next_deadline and utcnow() > next_deadline:
        next_deadline = next_deadline + timedelta(days=1)
    return {
        "job": row_to_dict(job),
        "state": state,
        "incident": row_to_dict(incident),
        "last_success": row_to_dict(last_success),
        "last_event": row_to_dict(last_event),
        "blocked_by": row_to_dict(parent),
        "next_deadline": next_deadline.isoformat() if next_deadline else None,
    }


BASE_TEMPLATE = """
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{{ title or app_name }}</title>
  <style>
    :root { color-scheme: light dark; font-family: system-ui, sans-serif; }
    body { margin: 0; background: #111827; color: #e5e7eb; }
    a { color: #93c5fd; text-decoration: none; }
    header { background: #020617; padding: 1rem 2rem; display: flex; gap: 1rem; align-items: center; }
    header strong { margin-right: auto; }
    main { padding: 2rem; max-width: 1200px; margin: auto; }
    .card { background: #1f2937; border: 1px solid #374151; border-radius: 12px; padding: 1rem; margin-bottom: 1rem; }
    .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 1rem; }
    .ok { color: #86efac; }
    .failure, .missed, .stale { color: #fca5a5; }
    .blocked, .running { color: #fde68a; }
    .badge { display: inline-block; border-radius: 999px; padding: .2rem .55rem; background: #374151; font-size: .8rem; }
    table { width: 100%; border-collapse: collapse; }
    th, td { border-bottom: 1px solid #374151; padding: .55rem; vertical-align: top; text-align: left; }
    input, textarea, select { width: 100%; box-sizing: border-box; background: #111827; color: #e5e7eb; border: 1px solid #4b5563; border-radius: 8px; padding: .55rem; }
    textarea { min-height: 8rem; font-family: ui-monospace, monospace; }
    label { display: block; margin: .75rem 0 .25rem; color: #cbd5e1; }
    button, .button { background: #2563eb; color: white; border: 0; border-radius: 8px; padding: .6rem .9rem; cursor: pointer; display: inline-block; }
    .danger { background: #dc2626; }
    .muted { color: #9ca3af; }
    pre { white-space: pre-wrap; background: #020617; padding: 1rem; border-radius: 8px; overflow: auto; }
    .flash { background: #064e3b; border: 1px solid #059669; padding: .75rem; border-radius: 8px; margin-bottom: 1rem; }
  </style>
</head>
<body>
  <header>
    <strong>{{ app_name }}</strong>
    {% if session.authenticated %}
      <a href="{{ url_for('dashboard') }}">Dashboard</a>
      <a href="{{ url_for('jobs') }}">Jobs</a>
      <a href="{{ url_for('events') }}">Events</a>
      <a href="{{ url_for('incidents') }}">Incidents</a>
      <a href="{{ url_for('settings') }}">Settings</a>
      <a href="{{ url_for('logout') }}">Logout</a>
    {% endif %}
  </header>
  <main>
    {% for message in get_flashed_messages() %}
      <div class="flash">{{ message }}</div>
    {% endfor %}
    {{ body|safe }}
  </main>
</body>
</html>
"""


def render_page(body: str, **context):
    return render_template_string(
        BASE_TEMPLATE,
        app_name=APP_NAME,
        body=render_template_string(body, **context),
        **context,
    )


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = os.environ.get("ADMIN_USERNAME", "admin")
        password = os.environ.get("ADMIN_PASSWORD", "changeme")
        if secrets.compare_digest(request.form.get("username", ""), username) and secrets.compare_digest(
            request.form.get("password", ""), password
        ):
            session["authenticated"] = True
            return redirect(request.args.get("next") or url_for("dashboard"))
        flash("Invalid username or password")
    return render_page(
        """
        <div class="card" style="max-width: 420px; margin: 3rem auto;">
          <h1>Login</h1>
          <form method="post">
            <label>Username</label><input name="username" autocomplete="username">
            <label>Password</label><input name="password" type="password" autocomplete="current-password">
            <p><button>Login</button></p>
          </form>
          <p class="muted">Default credentials are admin / changeme. Set ADMIN_USERNAME and ADMIN_PASSWORD before real use.</p>
        </div>
        """,
        title="Login",
    )


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
@require_ui_login
def dashboard():
    with get_db() as conn:
        evaluate_jobs(conn)
        conn.commit()
        statuses = [status_for_job(conn, job) for job in all_jobs(conn)]
        open_count = sum(1 for item in statuses if item["state"] in {"failure", "missed", "stale"})
        settings = settings_dict(conn)
    return render_page(
        """
        <h1>Backup status</h1>
        <div class="card">
          {% if open_count %}
            <h2 class="failure">{{ open_count }} abnormal check{{ 's' if open_count != 1 else '' }}</h2>
          {% else %}
            <h2 class="ok">All monitored checks are currently OK</h2>
          {% endif %}
          <p class="muted">Timezone: {{ settings.app_timezone }}. API token is shown on Settings.</p>
        </div>
        <div class="grid">
        {% for item in statuses %}
          <div class="card">
            <h3>{{ item.job.name }}</h3>
            <p><span class="badge {{ item.state }}">{{ item.state }}</span> <span class="muted">{{ item.job.group_name }}</span></p>
            {% if item.incident %}<p>{{ item.incident.reason }}</p>{% endif %}
            {% if item.blocked_by %}<p>Suppressed because {{ item.blocked_by.name }} is abnormal.</p>{% endif %}
            <p class="muted">Last success: {{ item.last_success.created_at if item.last_success else 'never' }}</p>
            <p class="muted">Next deadline: {{ item.next_deadline or 'none' }}</p>
            <p><a href="{{ url_for('edit_job', job_id=item.job.id) }}">Configure</a></p>
          </div>
        {% endfor %}
        </div>
        """,
        title="Dashboard",
        statuses=statuses,
        open_count=open_count,
        settings=settings,
    )


@app.route("/jobs")
@require_ui_login
def jobs():
    with get_db() as conn:
        jobs_list = all_jobs(conn)
    return render_page(
        """
        <h1>Jobs</h1>
        <p><a class="button" href="{{ url_for('new_job') }}">Add job</a></p>
        <div class="card">
        <table>
          <tr><th>Name</th><th>Slug</th><th>Expected</th><th>Grace</th><th>Depends on</th><th>Enabled</th></tr>
          {% for job in jobs_list %}
          <tr>
            <td><a href="{{ url_for('edit_job', job_id=job.id) }}">{{ job.name }}</a></td>
            <td><code>{{ job.slug }}</code></td>
            <td>{{ job.expected_time or '-' }} {{ job.timezone }}</td>
            <td>{{ job.grace_minutes }} min</td>
            <td>{{ job.depends_on or '-' }}</td>
            <td>{{ 'yes' if job.enabled else 'no' }}</td>
          </tr>
          {% endfor %}
        </table>
        </div>
        """,
        title="Jobs",
        jobs_list=jobs_list,
    )


JOB_FIELDS = [
    "slug",
    "name",
    "group_name",
    "enabled",
    "expected_time",
    "timezone",
    "grace_minutes",
    "stale_after_minutes",
    "depends_on",
    "title_regex",
    "message_regex",
    "success_regex",
    "failure_regex",
    "suppress_downstream",
    "notify_on_success",
    "collect_logs",
]


def form_to_job_data(form) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for field in JOB_FIELDS:
        if field in {"enabled", "suppress_downstream", "notify_on_success", "collect_logs"}:
            data[field] = 1 if form.get(field) == "on" else 0
        elif field in {"grace_minutes", "stale_after_minutes"}:
            value = form.get(field, "").strip()
            data[field] = int(value) if value else None
        else:
            value = form.get(field, "").strip()
            data[field] = value or None
    data["slug"] = data["slug"] or ""
    data["name"] = data["name"] or data["slug"]
    data["timezone"] = data["timezone"] or DEFAULT_TIMEZONE
    data["group_name"] = data["group_name"] or "Backups"
    data["grace_minutes"] = data["grace_minutes"] if data["grace_minutes"] is not None else 30
    data["success_regex"] = data["success_regex"] or DEFAULT_SUCCESS_REGEX
    data["failure_regex"] = data["failure_regex"] or DEFAULT_FAILURE_REGEX
    return data


def job_form(job: dict[str, Any], action: str) -> str:
    return """
    <h1>{{ 'Edit' if job.id else 'Add' }} job</h1>
    <div class="card">
    <form method="post" action="{{ action }}">
      <label>Slug</label><input name="slug" value="{{ job.slug or '' }}" required>
      <label>Name</label><input name="name" value="{{ job.name or '' }}" required>
      <label>Group</label><input name="group_name" value="{{ job.group_name or 'Backups' }}">
      <label><input type="checkbox" name="enabled" style="width:auto" {% if job.enabled %}checked{% endif %}> Enabled</label>
      <label>Expected local finish time (HH:MM)</label><input name="expected_time" value="{{ job.expected_time or '' }}" placeholder="03:45">
      <label>Timezone</label><input name="timezone" value="{{ job.timezone or default_timezone }}">
      <label>Grace minutes</label><input name="grace_minutes" type="number" value="{{ job.grace_minutes or 30 }}">
      <label>Stale after minutes (optional)</label><input name="stale_after_minutes" type="number" value="{{ job.stale_after_minutes or '' }}">
      <label>Depends on job slug</label><input name="depends_on" value="{{ job.depends_on or '' }}">
      <label>Gotify title regex</label><input name="title_regex" value="{{ job.title_regex or '' }}">
      <label>Gotify message regex</label><input name="message_regex" value="{{ job.message_regex or '' }}">
      <label>Success regex</label><input name="success_regex" value="{{ job.success_regex or '' }}">
      <label>Failure regex</label><input name="failure_regex" value="{{ job.failure_regex or '' }}">
      <label><input type="checkbox" name="suppress_downstream" style="width:auto" {% if job.suppress_downstream %}checked{% endif %}> Suppress downstream alerts when dependency is abnormal</label>
      <label><input type="checkbox" name="notify_on_success" style="width:auto" {% if job.notify_on_success %}checked{% endif %}> Notify on every success</label>
      <label><input type="checkbox" name="collect_logs" style="width:auto" {% if job.collect_logs %}checked{% endif %}> Store full messages/logs</label>
      <p><button>Save</button> <a href="{{ url_for('jobs') }}">Cancel</a></p>
    </form>
    </div>
    <div class="card">
      <h2>curl examples</h2>
      <pre>curl -fsS "{{ request.host_url.rstrip('/') }}/api/ping/{{ job.slug or 'job-slug' }}/start?token=YOUR_API_TOKEN"
curl -fsS -X POST "{{ request.host_url.rstrip('/') }}/api/ping/{{ job.slug or 'job-slug' }}/fail?token=YOUR_API_TOKEN" --data-binary @backup.log
curl -fsS "{{ request.host_url.rstrip('/') }}/api/ping/{{ job.slug or 'job-slug' }}/success?token=YOUR_API_TOKEN"</pre>
    </div>
    """


@app.route("/jobs/new", methods=["GET", "POST"])
@require_ui_login
def new_job():
    if request.method == "POST":
        data = form_to_job_data(request.form)
        with get_db() as conn:
            insert_job(conn, data)
            conn.commit()
        flash("Job created")
        return redirect(url_for("jobs"))
    return render_page(
        job_form({}, url_for("new_job")),
        title="Add job",
        job={},
        action=url_for("new_job"),
        default_timezone=DEFAULT_TIMEZONE,
    )


@app.route("/jobs/<int:job_id>", methods=["GET", "POST"])
@require_ui_login
def edit_job(job_id: int):
    with get_db() as conn:
        job = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if not job:
            return "Not found", 404
        if request.method == "POST":
            data = form_to_job_data(request.form)
            assignments = ", ".join([f"{field} = ?" for field in JOB_FIELDS])
            values = [data[field] for field in JOB_FIELDS] + [iso(), job_id]
            conn.execute(
                f"UPDATE jobs SET {assignments}, updated_at = ? WHERE id = ?",
                values,
            )
            conn.commit()
            flash("Job updated")
            return redirect(url_for("jobs"))
    return render_page(
        job_form(dict(job), url_for("edit_job", job_id=job_id)),
        title=f"Edit {job['name']}",
        job=dict(job),
        action=url_for("edit_job", job_id=job_id),
        default_timezone=DEFAULT_TIMEZONE,
    )


@app.route("/events")
@require_ui_login
def events():
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT e.*, j.name AS job_name
            FROM events e
            LEFT JOIN jobs j ON j.id = e.job_id
            ORDER BY e.created_at DESC
            LIMIT 200
            """
        ).fetchall()
    return render_page(
        """
        <h1>Recent events</h1>
        <div class="card"><table>
          <tr><th>Time</th><th>Job</th><th>Status</th><th>Source</th><th>Title</th><th>Message</th></tr>
          {% for row in rows %}
          <tr>
            <td>{{ row.created_at }}</td>
            <td>{{ row.job_name or 'unmatched' }}</td>
            <td class="{{ row.status }}">{{ row.status }}</td>
            <td>{{ row.source }}</td>
            <td>{{ row.title or '' }}</td>
            <td><pre>{{ row.message or '' }}</pre></td>
          </tr>
          {% endfor %}
        </table></div>
        """,
        title="Events",
        rows=rows,
    )


@app.route("/incidents")
@require_ui_login
def incidents():
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT i.*, j.name AS job_name, j.group_name
            FROM incidents i
            JOIN jobs j ON j.id = i.job_id
            ORDER BY COALESCE(i.resolved_at, '9999'), i.first_seen_at DESC
            LIMIT 200
            """
        ).fetchall()
    return render_page(
        """
        <h1>Incidents</h1>
        <div class="card"><table>
          <tr><th>Job</th><th>Status</th><th>Reason</th><th>First seen</th><th>Resolved</th><th>Notified</th></tr>
          {% for row in rows %}
          <tr>
            <td>{{ row.job_name }}</td>
            <td class="{{ row.status }}">{{ row.status }}</td>
            <td>{{ row.reason }}</td>
            <td>{{ row.first_seen_at }}</td>
            <td>{{ row.resolved_at or '-' }}</td>
            <td>{{ row.notification_sent_at or '-' }}</td>
          </tr>
          {% endfor %}
        </table></div>
        """,
        title="Incidents",
        rows=rows,
    )


@app.route("/settings", methods=["GET", "POST"])
@require_ui_login
def settings():
    editable = [
        "app_timezone",
        "retention_days",
        "alert_group_seconds",
        "daily_summary_time",
        "daily_summary_enabled",
        "gotify_out_url",
        "gotify_out_token",
        "gotify_poll_enabled",
        "gotify_poll_url",
        "gotify_poll_token",
        "gotify_poll_limit",
        "api_token",
    ]
    with get_db() as conn:
        if request.method == "POST":
            for key in editable:
                set_setting(conn, key, request.form.get(key, ""))
            conn.commit()
            flash("Settings saved")
            return redirect(url_for("settings"))
        current = settings_dict(conn)
    return render_page(
        """
        <h1>Settings</h1>
        <div class="card">
          <form method="post">
            {% for key in editable %}
              <label>{{ key }}</label>
              <input name="{{ key }}" value="{{ current.get(key, '') }}">
            {% endfor %}
            <p><button>Save settings</button></p>
          </form>
        </div>
        <div class="card">
          <h2>Configuration import/export</h2>
          <p><a class="button" href="{{ url_for('export_yaml') }}">Download YAML</a></p>
          <form method="post" action="{{ url_for('import_yaml') }}">
            <label>Paste YAML</label>
            <textarea name="yaml_text"></textarea>
            <p><button>Import YAML</button></p>
          </form>
        </div>
        <div class="card">
          <h2>Manual actions</h2>
          <form method="post" action="{{ url_for('poll_now') }}"><button>Poll Gotify now</button></form>
          <form method="post" action="{{ url_for('evaluate_now') }}"><button>Evaluate checks now</button></form>
        </div>
        """,
        title="Settings",
        editable=editable,
        current=current,
    )


@app.route("/config/export.yaml")
@require_ui_login
def export_yaml():
    with get_db() as conn:
        payload = {
            "settings": settings_dict(conn),
            "jobs": [dict(row) for row in all_jobs(conn)],
        }
    return Response(
        yaml.safe_dump(payload, sort_keys=False),
        mimetype="application/x-yaml",
        headers={"Content-Disposition": "attachment; filename=backup-coalescer.yaml"},
    )


@app.route("/config/import.yaml", methods=["POST"])
@require_ui_login
def import_yaml():
    payload = yaml.safe_load(request.form.get("yaml_text", "")) or {}
    with get_db() as conn:
        for key, value in (payload.get("settings") or {}).items():
            set_setting(conn, str(key), str(value))
        for job in payload.get("jobs") or []:
            data = {field: job.get(field) for field in JOB_FIELDS if field in job}
            existing = conn.execute("SELECT * FROM jobs WHERE slug = ?", (data.get("slug"),)).fetchone()
            if existing:
                merged = dict(existing)
                merged.update({key: value for key, value in data.items() if value is not None})
                merged["success_regex"] = merged.get("success_regex") or DEFAULT_SUCCESS_REGEX
                merged["failure_regex"] = merged.get("failure_regex") or DEFAULT_FAILURE_REGEX
                merged["timezone"] = merged.get("timezone") or DEFAULT_TIMEZONE
                merged["group_name"] = merged.get("group_name") or "Backups"
                merged["grace_minutes"] = merged.get("grace_minutes") if merged.get("grace_minutes") is not None else 30
                assignments = ", ".join([f"{field} = ?" for field in JOB_FIELDS])
                values = [merged.get(field) for field in JOB_FIELDS] + [iso(), existing["id"]]
                conn.execute(f"UPDATE jobs SET {assignments}, updated_at = ? WHERE id = ?", values)
            else:
                insert_job(conn, data)
        conn.commit()
    flash("Configuration imported")
    return redirect(url_for("settings"))


@app.route("/actions/poll-now", methods=["POST"])
@require_ui_login
def poll_now():
    with get_db() as conn:
        inserted = poll_gotify_once(conn)
        evaluate_jobs(conn)
        conn.commit()
    flash(f"Gotify poll complete; {inserted} new messages imported")
    return redirect(url_for("settings"))


@app.route("/actions/evaluate-now", methods=["POST"])
@require_ui_login
def evaluate_now():
    with get_db() as conn:
        evaluate_jobs(conn)
        process_notifications(conn)
        conn.commit()
    flash("Checks evaluated")
    return redirect(url_for("settings"))


@app.route("/api/status")
@require_api_token
def api_status():
    with get_db() as conn:
        evaluate_jobs(conn)
        conn.commit()
        return jsonify([status_for_job(conn, job) for job in all_jobs(conn)])


@app.route("/api/ping/<slug>", methods=["GET", "POST"])
@require_api_token
def api_ping_default(slug: str):
    return handle_ping(slug, "success")


@app.route("/api/ping/<slug>/<action>", methods=["GET", "POST"])
@require_api_token
def api_ping(slug: str, action: str):
    return handle_ping(slug, action)


def handle_ping(slug: str, action: str):
    body = request.get_data(as_text=True) if request.data else ""
    payload = request.get_json(silent=True) or {}
    title = str(payload.get("title") or request.args.get("title") or f"{slug} {action}")
    message = str(payload.get("message") or body or request.args.get("message") or "")
    with get_db() as conn:
        job = conn.execute("SELECT * FROM jobs WHERE slug = ?", (slug,)).fetchone()
        if not job:
            return jsonify({"error": "unknown job slug"}), 404
        status = classify_status(job, action, title, message)
        event_id = record_event(
            conn,
            job=job,
            source="http-ping",
            action=action,
            status=status,
            title=title,
            message=message,
            raw=payload,
        )
        evaluate_jobs(conn)
        conn.commit()
    return jsonify({"ok": True, "event_id": event_id, "status": status})


@app.route("/api/gotify/message", methods=["POST"])
@app.route("/message", methods=["POST"])
@require_api_token
def api_gotify_message():
    payload = request.get_json(silent=True) or request.form.to_dict() or {}
    title = str(payload.get("title") or "")
    message = str(payload.get("message") or "")
    with get_db() as conn:
        job = match_job(conn, title, message)
        status = classify_status(job, "message", title, message)
        event_id = record_event(
            conn,
            job=job,
            source="gotify-compatible",
            action="message",
            status=status,
            title=title,
            message=message,
            raw=payload,
        )
        evaluate_jobs(conn)
        conn.commit()
    return jsonify({"ok": True, "event_id": event_id, "matched_job": job["slug"] if job else None, "status": status})


@app.route("/healthz")
def healthz():
    return jsonify({"ok": True, "time": iso()})


def create_app() -> Flask:
    init_db()
    if not app.config.get("BACKGROUND_THREAD_STARTED"):
        app.config["BACKGROUND_THREAD_STARTED"] = True
        thread = threading.Thread(target=background_loop, daemon=True)
        thread.start()
    return app


create_app()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
