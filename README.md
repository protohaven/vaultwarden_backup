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

## Restore

Each archive (`vaultwarden_backup_<timestamp>.tar.gz`) contains the contents
of Vaultwarden's `/data` — `config.json`, RSA keys, `attachments/`, `sends/`,
`icon_cache/` — plus a `db_<timestamp>.sqlite3` snapshot created by
`/vaultwarden backup`. The live `db.sqlite3`, `db.sqlite3-wal` and
`db.sqlite3-shm` files are excluded on purpose, so the snapshot is the
database to restore from.

1. Download the archive from Google Drive (the link is in the success alert).
2. Stop Vaultwarden and move the current data dir aside — never overwrite it
   in place, it is your rollback point:

   ```sh
   docker compose stop vaultwarden
   mv data "data.old-$(date +%F)"
   mkdir data
   ```

3. Extract the archive into the data dir:

   ```sh
   tar -xzf vaultwarden_backup_<timestamp>.tar.gz -C data
   ```

   If the archive contains more than one `db_*.sqlite3`, use the newest.

4. Promote the snapshot to the live database, with the container still
   stopped, and clear any stale WAL/SHM files:

   ```sh
   rm -f data/db.sqlite3-wal data/db.sqlite3-shm
   mv data/db_*.sqlite3 data/db.sqlite3
   ```

5. If Vaultwarden runs as a non-root user, fix ownership (the default image
   runs as root, in which case extracting as root is already correct):

   ```sh
   chown -R 1000:1000 data
   ```

6. Start Vaultwarden and check the logs:

   ```sh
   docker compose up -d vaultwarden
   docker compose logs -f vaultwarden
   ```

7. Verify the web vault: log in, check that items/folders are present,
   attachments open, and a Send works. Confirm `db.sqlite3-wal` and
   `db.sqlite3-shm` reappear beside `db.sqlite3` while it runs.
8. Once satisfied, delete the old data dir: `rm -rf data.old-*`.

### What is not in the backup

- Docker/host configuration: `compose.yaml`, `.env`, `ADMIN_TOKEN`, `DOMAIN`,
  SMTP and other environment variables, and reverse-proxy/TLS config. Keep
  these in your own config repo or notes.
- Data stored outside `/data`: if `DATABASE_URL` (MySQL/PostgreSQL) or
  `S3_*` attachments/sends are configured, they are not in the archive. This
  sidecar assumes the default SQLite + local-files setup.
- `config.json` carries Vaultwarden's config/keys and `attachments/` holds
  user secrets — treat archives as sensitive as the credentials.

Test a restore into a throwaway stack/volume occasionally (e.g. after
upgrading Vaultwarden) so you know the archive is usable before you need it.
Always restore into a new data dir/volume and verify before deleting the old
one.

## Notes

- The Docker socket mount is required so this sidecar can run `docker exec`
  inside the Vaultwarden container. This grants substantial host access, so run
  this container only on the Docker host where Vaultwarden runs.
- The service account credentials are mounted read-only at
  `/secrets/credentials.json`.
- The app requests only the `drive.file` OAuth scope, so it cannot read other
  files in the Drive account.
