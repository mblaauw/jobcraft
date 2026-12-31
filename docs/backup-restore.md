# Backup and restore on the Docker host

Run `deploy/backup.py` on the host with Python 3.11 or newer. It takes an online
SQLite snapshot, checks the database, and includes the following published files.

- `users/` contains member workspaces.
- `jobs/`, `templates/` and `profile/` belong to the original account.
- `sources.yaml` holds the original source import. SQLite stores the current configuration.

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

Use the host account that owns `~/apps/jobcraft` and can read the application
files. After the first startup, create and check a backup before enabling cron.
This also creates the private log directory. A missing directory would prevent
the shell from even starting the backup.

```sh
cd ~/apps/jobcraft && /usr/bin/python3 deploy/backup.py --label daily --keep 14
```

Check for `backup ok` and verify the printed filename as described below. Use
`crontab -e` to add or replace this entry once. It runs at 02:30 in the cron
daemon's time zone. Leave unrelated entries intact.

    30 2 * * * cd ~/apps/jobcraft && /usr/bin/python3 deploy/backup.py --label daily --keep 14 >> ../jobcraft-backups/backup.log 2>&1

Check `backup.log` regularly for successful runs and missing days.

## Check a backup

Set `ARCHIVE` to the absolute path of a trusted daily or predeploy archive.

```sh
cd ~/apps/jobcraft && python3 deploy/backup.py --verify "${ARCHIVE:?Choose a backup first}"
```

Check for exit status zero, database integrity `ok`, and the expected file and row
counts. The embedded manifest checks for accidental damage and missing documents.
Older archives without a manifest fail this check. Keep them for manual recovery
and inspect them in isolation. They can lack the original account's generated
documents even when the database is intact.

## Restore

Use the following procedure only for a current daily or predeploy backup. **Full
copies** (`jobcraft-full-*.tgz`) already have a top-level `data/` directory.
They lack a manifest. Inspect a trusted copy with `tar -tzf` instead of
`--verify`. Restoring either format can bring back deleted accounts.
Extract full copies into an empty private directory offline and follow the
[clean recovery guide](privacy-migration.md) on the extracted `data/`. Reconcile
old sessions and outstanding tasks before restarting to avoid replaying charges.

Rehearse with the intended app version in isolation. Open a Word file and PDF
from each account layout in use. For an authorized live restore, reserve a
maintenance window, confirm the backup folder and app share a filesystem,
block new requests and verify that no other process uses `data/`. Wait for
pending work to finish. Keep the same `ARCHIVE` setting and run the entire
block together. It stages the replacement before stopping services.

```sh
(
  set -eu
  umask 077
  cd ~/apps/jobcraft
  test -d data && test ! -L data || exit 1
  python3 deploy/backup.py --verify "${ARCHIVE:?Choose a backup first}"
  recovery=$(mktemp -d ../jobcraft-backups/restore.XXXXXXXX)
  mkdir "$recovery/new"
  tar -xzf "$ARCHIVE" -C "$recovery/new"
  test -s "$recovery/new/app.db"
  compose() { docker compose -f compose.yaml -f deploy/compose.vps.yml "$@"; }
  idle() {
    python3 - <<'PYTHON'
import sqlite3
with sqlite3.connect("file:data/app.db?mode=ro", uri=True) as db:
    if db.execute("SELECT 1 FROM tasks WHERE status IN ('queued','running') LIMIT 1").fetchone():
        raise SystemExit("Unfinished work. Check tasks before restoring.")
PYTHON
  }
  idle
  compose stop app worker
  running=$(compose ps -q app worker)
  test -z "$running"
  idle
  mv data "$recovery/previous"
  mv "$recovery/new" data
  compose up -d
)
```

If a step fails, keep both copies. Identify which directory is active before
restarting. After a successful switch, check web health and the worker heartbeat
and retain `../jobcraft-backups/restore.*/previous` for rollback. Always pass
both `-f` files so the app stays on the proxy network. The app rebuilds the meaning index and
caches. For individual files, extract the member's `users/<id>` or the original
account's `jobs/`, `templates/` and `profile/` to a separate directory. Do not send
an entire backup to an individual account holder.
