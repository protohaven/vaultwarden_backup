# vaultwarden_backup

Sidecar container that backs up an adjacent Vaultwarden Docker container to
Google Drive every night.

## Setup

1. Put a Google service-account JSON key in `./credentials.json` and run
   `chmod 600 ./credentials.json`. The service account needs write access to
   the Drive folder used for backups.
2. Copy `.env.example` to `.env` and set `DRIVE_PARENT_ID` to that folder ID.
   Set `DISCORD_WEBHOOK_URL` to receive success/failure alerts.
3. Start the container:

   ```sh
   docker compose up -d --build
   ```

The container sleeps until `BACKUP_TIME` (default `02:00`) each day, then:

- runs `/vaultwarden backup` inside the Vaultwarden container
- streams `/data` out as a gzipped tar, excluding the live SQLite DB files
- uploads the archive to the configured Google Drive folder
- sends a success alert to the configured Discord webhook
- removes the temporary SQLite snapshot from the Vaultwarden data dir

`RUN_ON_START=true` will run one backup immediately at startup.

Failures are also posted to the Discord webhook.

## Notes

- The Docker socket mount is required so this sidecar can run `docker exec`
  inside the Vaultwarden container. This grants substantial host access, so run
  this container only on the Docker host where Vaultwarden runs.
- The service account credentials are mounted read-only at
  `/secrets/credentials.json`.
- The app requests only the `drive.file` OAuth scope, so it cannot read other
  files in the Drive account.
