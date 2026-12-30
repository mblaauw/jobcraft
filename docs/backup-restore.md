# Backup and restore on the Docker host

Run `deploy/backup.py` on the host with Python 3.11 or newer. It takes an online
SQLite snapshot, checks the database, and includes the following published files.

- `users/` contains member workspaces.
- `jobs/`, `templates/` and `profile/` belong to the original account.
- `sources.yaml` configures the shared catalogue.

New archives omit diagnostic and activity files, links, staging, failed AI
replies, vacancy readings, preview PNGs, feedback files, the meaning index
and `.env.local`. The copied database drops login sessions, invitations and
token counts, then compacts free pages. Queued and running tasks are marked
interrupted in the copy. Reconcile results and provider charges before
manually starting a new request. An older archive can still replay paid work.
Inspect it offline and resolve unfinished tasks before starting any services. Other historical account data remains.
Use the [offline cleanup](privacy-migration.md) before restoring historical data.
Older verified archives may still contain readings and active session records. Keep the original account's external seed material and server
configuration separately. A database upgrade backup alone cannot restore documents.

For each document in the database copy, the backup requires a Word file and any
recorded PDF under the correct account's jobs directory. It records their SHA-256
hashes in `document-sha256.json`, then reads the archive back and compares every
referenced document before publishing it or pruning older copies. Database and
filesystem writes can overlap. A missing, changed or empty document fails the run.
Retry once writers finish. If it still fails, preserve earlier copies and investigate
the missing files before attempting another deployment.

Backups land next to the app folder in `~/apps/jobcraft-backups` (directory mode 0700,
archive mode 0600).

- Cron keeps the newest 14 daily `jobcraft-daily-<stamp>.tgz` archives.
- `scripts/deploy_vps.sh` keeps the newest 5 `jobcraft-predeploy-<stamp>.tgz`
  archives. A failed backup stops the deploy.
- With `FULL_COPY=1` it also writes a `jobcraft-full-<stamp>.tgz` archive: all
  of `data/`, taken while the app is stopped. These hold logs, sign-ins and
  everything else the other archives leave out. Treat them as the most
  sensitive copies. Nothing removes them: delete old ones yourself. `--verify`
  does not apply to them.

The server and its backups share a disk. Store an additional copy in a protected
off-host location to cover disk loss.

    scp 'user@host:apps/jobcraft-backups/jobcraft-daily-*.tgz' ~/jobcraft-backups/

## Daily schedule

Install once as the host user that owns `~/apps/jobcraft`. The schedule uses UTC.

    ( crontab -l 2>/dev/null | grep -v 'deploy/backup.py'; \
      echo '30 2 * * * cd ~/apps/jobcraft && /usr/bin/python3 deploy/backup.py --label daily --keep 14 >> ../jobcraft-backups/backup.log 2>&1' ) | crontab -

Every run adds one line to `backup.log`, `backup ok: ...` or `backup mislukt: ...`.

## Check a backup

    cd ~/apps/jobcraft && python3 deploy/backup.py --verify ../jobcraft-backups/<file>.tgz

Check for exit status zero, database integrity `ok`, and the expected file and row
counts. The embedded manifest checks for accidental damage and missing documents.
Use archives from trusted storage only. Older archives without a manifest fail this
check. Keep them for manual recovery and inspect them in isolation. They can lack
the original account's generated documents even when the database is intact.

## Restore

Verify the archive before stopping the app. On a rehearsal, extract it to an empty
private directory and open a Word file and PDF from each account layout in use.
For a live restore, stop writers first and retain the current folder.

    cd ~/apps/jobcraft
    docker compose -f compose.yaml -f deploy/compose.vps.yml stop app worker
    recovery=$(mktemp -d ../jobcraft-backups/rollback.XXXXXXXX) || exit 1
    mv data "$recovery/data" || exit 1
    mkdir -m 700 data && tar -xzf ../jobcraft-backups/<file>.tgz -C data || exit 1
    docker compose -f compose.yaml -f deploy/compose.vps.yml up -d

Run these lines one at a time. If a line fails, stop there: the `|| exit 1` closes the
shell so the next line cannot run on a half-moved folder.

A `jobcraft-full-<stamp>.tgz` archive from an update with `FULL_COPY=1` is a plain copy of
the whole `data` folder, so it already contains the folder name. It has no manifest, so
`--verify` does not apply to it: list it with `tar -tzf` instead. Restore it without
making `data` first and without `-C data`:

    tar -xzf ../jobcraft-backups/jobcraft-full-<stamp>.tgz || exit 1

With `-C data` the database would land in `data/data/` and the app would start empty.
Either kind of restore brings back accounts that were removed after the archive was made.

Always pass both `-f` files so the app stays on the proxy network. The app rebuilds
the meaning index and caches. To recover individual files, extract the member's
`users/<id>` or the original account's `jobs/`, `templates/` and `profile/` to a
separate directory. Do not send an entire backup to an individual account holder.
