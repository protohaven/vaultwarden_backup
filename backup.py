#!/usr/bin/env python3
"""Nightly sidecar backup for a local Vaultwarden container.

The container runs this process continuously. At BACKUP_TIME each day it:
  1. runs ``/vaultwarden backup`` inside the Vaultwarden container
  2. streams a filtered tar.gz of the Vaultwarden data dir out of it
  3. uploads the archive to Google Drive
  4. cleans up the temporary SQLite snapshot inside Vaultwarden
"""

import json
import logging
import os
import re
import tempfile
import time
from datetime import datetime, timedelta
from os.path import basename, getsize
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

import docker
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

log = logging.getLogger("vaultwarden_backup")

BACKUP_PATH_RE = re.compile(r"Backup to '([^']+)' was successful")
# Discord's Cloudflare edge rejects the default "Python-urllib/x.y" User-Agent
# with HTTP 403 (Cloudflare error 1010), so always send a custom one.
DISCORD_USER_AGENT = "DiscordBot (vaultwarden-backup, 1.0)"
DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive.file"]


def _drive_service():
    creds = service_account.Credentials.from_service_account_file(
        os.environ["GOOGLE_APPLICATION_CREDENTIALS"]
    ).with_scopes(DRIVE_SCOPES)
    return build("drive", "v3", credentials=creds)


def upload_to_drive(src, name, parent_id):
    """Upload a local file to Google Drive and return its file ID."""
    media = MediaFileUpload(
        src, mimetype="application/x-gzip-compressed", resumable=True
    )
    file = (
        _drive_service()
        .files()
        .create(
            body={"name": name, "parents": [parent_id]},
            media_body=media,
            fields="id",
            supportsAllDrives=True,
        )
        .execute()
    )
    return file["id"]


def _docker_client():
    return docker.APIClient(
        base_url=os.environ.get("DOCKER_HOST", "unix://var/run/docker.sock")
    )


def _exec(container, cmd):
    """Run a command in a container and return (exit_code, output)."""
    cli = _docker_client()
    exec_id = cli.exec_create(container, cmd, stdout=True, stderr=True)
    output = cli.exec_start(exec_id)
    return cli.exec_inspect(exec_id)["ExitCode"], output


def _run(container, cmd, check=True):
    exit_code, output = _exec(container, cmd)
    if check and exit_code != 0:
        raise RuntimeError(f"Command failed ({exit_code}): {cmd}: {output!r}")
    return exit_code, output


def _stream_to_file(container, cmd, dest):
    """Stream a command's stdout from a container into a local file."""
    cli = _docker_client()
    exec_id = cli.exec_create(container, cmd, stdout=True, stderr=True)
    with open(dest, "wb") as f:
        for chunk in cli.exec_start(exec_id, stream=True):
            f.write(chunk)
    exit_code = cli.exec_inspect(exec_id)["ExitCode"]
    if exit_code != 0:
        raise RuntimeError(f"Command failed ({exit_code}): {cmd}")


def backup_vaultwarden(container, data_dir, dest):
    """Create a tar.gz backup of the Vaultwarden data dir and return its size."""
    exit_code, output = _run(container, ["/vaultwarden", "backup"])
    if exit_code != 0:
        raise RuntimeError(f"Vaultwarden backup command failed: {output!r}")

    match = BACKUP_PATH_RE.search(output.decode("utf-8", "replace"))
    if not match:
        raise RuntimeError(f"Could not parse Vaultwarden backup path: {output!r}")
    backup_file = match.group(1)

    # Remove stale local snapshots; uploaded archives are the real backups.
    _run(
        container,
        [
            "find",
            data_dir,
            "-maxdepth",
            "1",
            "-type",
            "f",
            "-name",
            "db_*.sqlite3",
            "!",
            "-name",
            basename(backup_file),
            "-delete",
        ],
        check=False,
    )

    try:
        _stream_to_file(
            container,
            [
                "tar",
                "-C",
                data_dir,
                "--exclude=db.sqlite3",
                "--exclude=db.sqlite3-wal",
                "--exclude=db.sqlite3-shm",
                "-czf",
                "-",
                ".",
            ],
            dest,
        )
    finally:
        _run(container, ["rm", "-f", backup_file], check=False)

    return getsize(dest)


def next_backup_dt(now, backup_time):
    """Return the next datetime matching HH:MM in ``backup_time``."""
    hour, minute = (int(x) for x in backup_time.split(":", maxsplit=1))
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target


def _read_http_error_body(exc):
    """Return the (truncated) response body of an HTTPError, if readable."""
    try:
        raw = exc.read()
    except Exception:  # pylint: disable=broad-exception-caught
        return "<unreadable body>"
    text = raw.decode("utf-8", "replace").strip()
    return text[:500] if text else "<empty body>"


def _discord_error_hint(status, body):
    """Return a hint for common Discord webhook failures."""
    if status == 403 and "1010" in body:
        return " (blocked by Cloudflare; check the User-Agent header)"
    if status in (401, 404) or '"code": 10015' in body:
        return " (webhook URL is invalid or was deleted)"
    if status == 403:
        return " (webhook lacks permission or was deleted)"
    if status == 429:
        return " (rate limited by Discord)"
    return ""


def send_discord_message(content):
    """Send a Discord webhook message. Missing/invalid webhooks are logged."""
    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL")
    if not webhook_url:
        log.info("DISCORD_WEBHOOK_URL not set; skipping Discord alert")
        return
    if not webhook_url.startswith("https://"):
        log.warning("Refusing to send Discord alert over a non-HTTPS URL")
        return

    try:
        data = json.dumps({"content": content}).encode("utf-8")
        request = Request(
            webhook_url,
            data=data,
            headers={
                "Content-Type": "application/json",
                "User-Agent": DISCORD_USER_AGENT,
            },
            method="POST",
        )
        with urlopen(request, timeout=10) as response:
            log.info("Discord alert sent (HTTP %s)", response.status)
    except HTTPError as exc:
        body = _read_http_error_body(exc)
        log.warning(
            "Failed to send Discord alert (HTTP %s): %s%s",
            exc.code,
            body,
            _discord_error_hint(exc.code, body),
        )
    except Exception:  # pylint: disable=broad-exception-caught
        log.warning("Failed to send Discord alert", exc_info=True)


def run_backup(container, data_dir, parent_id, tz):
    """Perform one full backup-and-upload cycle and return its result."""
    now = datetime.now(tz)
    with tempfile.TemporaryDirectory() as tmpdir:
        dest = Path(tmpdir) / "vaultwarden_backup.tar.gz"
        size = backup_vaultwarden(container, data_dir, str(dest))
        name = f"vaultwarden_backup_{now.isoformat()}.tar.gz"
        file_id = upload_to_drive(str(dest), name, parent_id)
        log.info("Uploaded %s (%s bytes) as Drive file %s", name, size, file_id)
        return name, size, file_id


def main():
    """Wait for BACKUP_TIME each day and run the backup forever."""
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    parent_id = os.environ["DRIVE_PARENT_ID"]
    container = os.environ.get("VAULTWARDEN_CONTAINER", "vaultwarden")
    data_dir = os.environ.get("VAULTWARDEN_DATA_DIR", "/data")
    backup_time = os.environ.get("BACKUP_TIME", "02:00")
    tz = ZoneInfo(os.environ.get("TZ", "America/New_York"))

    def run_and_notify():
        try:
            name, size, file_id = run_backup(container, data_dir, parent_id, tz)
            send_discord_message(
                f"✅ Vaultwarden backup uploaded: {name} ({size} bytes) "
                f"https://drive.google.com/file/d/{file_id}/view"
            )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            log.exception("Nightly Vaultwarden backup failed; will retry tomorrow")
            send_discord_message(
                f"❌ Vaultwarden backup failed: {exc}\n"
                "This alert is from the Vaultwarden backup sidecar running on "
                "the container host — not a Cronicle job."
            )

    if os.environ.get("RUN_ON_START", "").lower() in ("1", "true", "yes"):
        log.info("RUN_ON_START set; backing up immediately")
        run_and_notify()

    while True:
        now = datetime.now(tz)
        target = next_backup_dt(now, backup_time)
        sleep_seconds = max(1.0, (target - now).total_seconds())
        log.info(
            "Next Vaultwarden backup at %s (%0.0fs from now)", target, sleep_seconds
        )
        time.sleep(sleep_seconds)
        run_and_notify()


if __name__ == "__main__":
    main()
