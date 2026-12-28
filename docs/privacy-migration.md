# Historical privacy audit and clean recovery

Use a trusted local checkout and private storage. The default command only
counts risks. It never logs names, paths, prompts, matches or account values.

```sh
uv run python -m deploy.privacy --data data --runtime .runtime --seed seed --check-text
```

Omit optional roots that do not exist. Pass each physical root only once.
For a nonstandard installation pass the actual directories. A Docker runtime
inside the data directory is counted automatically. Inspect any separate,
trusted backup in a private, isolated restore directory. The scanner counts
archives without extracting them. Do not start workers against old backups.

## Read the report

- File counts flag shared readings, legacy vectors, failed proposals, staged
  uploads, diagnostics, media, credentials, snapshots and broad permission
  bits. Directory permissions and ACLs can further limit access. Counts alone
  do not prove exposure. Links and special files are skipped.
- Database counts flag old job fields, duplicated metadata, unverified token
  frequencies, shared import facts and session records. A WAL or journal
  requiring a consistent snapshot is reported as `needs_snapshot`. Offline
  cleanup uses SQLite's backup API to include committed WAL pages. Old schema
  versions get only a partial inventory. Totals include repeated snapshots.
- `--check-text` uses the project's public/private section rules. It compares
  normalized private lines of at least 24 characters with public projections,
  generated Word, PDF and text files, draft projections, readings and diagnostic
  files in the same root. Review matches and unreadable files privately.
  Common phrases can match. Short identifiers, paraphrases, pictures, external
  downloads, provider archives and most database payloads are outside the test.
  Use this option only on trusted local files.

## Resolve an abandoned shared scan retry

An interrupted scan can leave one automatic retry waiting when a worker
never comes back. The default report counts it under `stale_scan_retries`
only if the retry is the newest task, at least 30 days old, and the sole
unfinished item. Both scan records must be shared, with the original dedupe
key, empty payloads and one attempt. The retry must have been created within
one second of the interruption and have no start, heartbeat, result or error.

If the retry is obsolete, stop all writers and use this separate command.

```sh
uv run python -m deploy.privacy --data data --cancel-stale-scan-retry
uv run python -m deploy.privacy --data data
```

This changes the original queue. Both role locks, a SQLite write transaction,
integrity and ownership checks protect the update. It marks the retry cancelled,
keeps both records and clears a stuck running indicator. No scan or provider
runs. Use the normal scan control later to request new work if needed.
For any other unfinished task, inspect it in the application and let valid
work finish. Clean copies still require an idle queue.

## Produce a clean copy

1. Preserve an independent rollback copy of the full workspace, seed material
   and configuration outside the checkout. Protect it as sensitive, including
   its logs, credential files and any old sessions. Confirm account access
   before retiring bootstrap credentials. Schedule the change when no tasks
   are queued or running. Stop the web and worker roles plus any other writers.
2. Run the following in a private location with room for a database copy and
   compressed archive. The destination must be new, outside the data root.
   Nothing is restored by this command.

```sh
umask 077
mkdir -p ../jobcraft-backups
uv run python -m deploy.privacy --data data --clean-copy ../jobcraft-backups/clean.tgz
python3 deploy/backup.py --verify ../jobcraft-backups/clean.tgz
```

The command acquires both application locks. Ordinary lock files and SQLite
sidecars may be created. Data changes occur only in a temporary snapshot.
The tool accepts ownership-migrated databases at schema versions 8 and 9.
It refuses uncertain ownership, conflicting facts, unknown workspaces,
active tasks, links, missing referenced files or failed integrity checks.
Both an original account and a valid owner for every personal row must exist.
Only recognized workspace file types enter the archive. In job folders a clean
copy includes registered Word and PDF versions. The database holds their metadata.
Unregistered files, raw job snapshots and duplicate JSON files stay in the original.
Keep independent copies of any custom material outside the supported layouts.
Resolve those findings separately and rerun. Never clear a queue or assign
an orphan to a different account to force the check through.

3. Rehearse locally, keeping the extracted directory private and offline.

```sh
trial=$(mktemp -d ../jobcraft-backups/trial.XXXXXXXX) || exit 1
tar -xzf ../jobcraft-backups/clean.tgz -C "$trial" || exit 1
uv run python -m deploy.privacy --data "$trial" --check-text
```

Compare account and document counts, votes, spending history, draft status and
profile history with the source. Open representative Word and PDF versions
from both account layouts. The archive is sensitive and unencrypted. The
database retains users, password hashes, answers, private imports, application
state, verdicts, usage records and authored documents. Old account fields move
to the original owner's state with existing values taking precedence.
Private vacancy facts move by exact import owner. Finished queue entries keep
their status and timing while dropping payloads, results and error messages.
Old references become
workspace-relative. No schema changes are made.

4. Only after verification and authorization, follow the
   [restore procedure](backup-restore.md) using the clean archive and a fresh
   runtime directory. Keep seed and environment settings separate. Login
   sessions and invitations expire. Cached readings are omitted because old
   shared files cannot reliably identify an owner. Rebuilding readings can
   cost money. Keep providers disabled during rehearsal. Token frequencies,
   feedback and the local index rebuild from current data. Recheck old
   documents before sharing them. Their contents remain unchanged.
5. For rollback, stop both roles, preserve the trial workspace separately
   and put the untouched original back with the matching application revision.
   Reconcile any newer writes before rollback. Old sessions can return with
   a raw database. Keep it isolated until access has been reviewed.

No source files or old backups are erased. After the recovery window, review
historical copies, old deployments, logs, screenshots, runtime caches and
bootstrap files against the retention policy. Retire only confirmed obsolete
copies with explicit authorization. A clean archive does not erase source
media, snapshots, offsite backups or copies already shared.
