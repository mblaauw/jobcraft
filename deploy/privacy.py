"""Count privacy risks locally. Maintenance actions require an explicit offline option."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import stat
import sys
import tempfile
from collections import Counter
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path

from app import runtime_lock, workspace_paths
from app.publication import job_reference
from deploy import backup

# Fields still used by _job_select as a fallback for the original account.
_FIELDS = ("status", "vote", "match_score", "match_reason", "profile_hash", "rank_score",
           "typed_signals", "signals_key", "signal_confidence")
_DEFAULTS = ("'new'", "0", *("NULL" for _ in _FIELDS[2:]))
_LEGACY = " OR ".join(f"j.{k} IS NOT {v}" for k, v in zip(_FIELDS, _DEFAULTS, strict=True))
_PUBLIC = "(j.source_id IS NULL OR j.source_id NOT LIKE 'import:%')"
_GLOBAL = (
    "scan_status", "scan_summary", "ownership_v1", "token_df_total", "token_df_public_total",
    "scheduler_last_fire", "source_health", "digest_last_tick", "worker_heartbeat", "model_routes",
    "model_reasoning", "scan_schedule_enabled", "scan_schedule_times", "catalogue_version",
    "posted_at_normalized_v2", "raw_verdicts_v1", "search_text_v1", "places_from_text_v1",
)
_SHADOW = ("key IN (SELECT key FROM user_meta WHERE owner='legacy') AND key NOT GLOB 'job_facts:*' "
           "AND key NOT GLOB 'detail_fetched:*' AND key NOT IN (" + ",".join("?" for _ in _GLOBAL) + ")")
_BLOCKERS = ("missing_original", "unknown_owners", "foreign_metadata", "unfinished_tasks", "foreign_rows", "unowned_imports", "conflicting_facts", "ambiguous_state")
_FACTS = """FROM meta m JOIN jobs j ON m.key='job_facts:'||j.id
           LEFT JOIN user_meta u ON u.key=m.key AND 'import:'||u.owner=j.source_id
           WHERE j.source_id LIKE 'import:%'"""


def _stale_retry(con: sqlite3.Connection) -> int | None:
    """Identify a dormant restart retry, never a new scan or a running handler."""
    if con.execute("SELECT count(*) FROM tasks WHERE status IN ('queued','running')").fetchone()[0] != 1:
        return None
    row = con.execute("""
        SELECT q.id FROM tasks q
        WHERE q.kind='scan' AND q.owner IS NULL AND q.status='queued' AND q.attempts=1
          AND q.dedupe_key='scan' AND q.payload_json='{}' AND q.started_at IS NULL
          AND q.heartbeat_at IS NULL AND q.finished_at IS NULL AND q.error IS NULL AND q.result_json IS NULL
          AND julianday(q.created_at) <= julianday('now','-30 days')
          AND q.id=(SELECT max(id) FROM tasks)
          AND EXISTS (
              SELECT 1 FROM tasks t WHERE t.id<q.id AND t.status='interrupted' AND t.kind='scan'
                AND t.owner IS NULL AND t.dedupe_key='scan' AND t.payload_json='{}' AND t.attempts=1
                AND (julianday(q.created_at)-julianday(t.finished_at))*86400 BETWEEN 0 AND 1
          )
    """).fetchone()
    return row[0] if row else None


def _database(con: sqlite3.Connection) -> dict:
    def scalar(sql, args=()):
        return con.execute(sql, args).fetchone()[0]

    result = {"schema": scalar("PRAGMA user_version")}
    if result["schema"] not in (8, 9) or not scalar("SELECT count(*) FROM meta WHERE key='ownership_v1'"):
        result["unsupported"] = 1
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for name in ("auth_sessions", "token_df", "profiles", "documents"):
            if name in tables:
                result[name] = scalar(f"SELECT count(*) FROM {name}")
        return result
    con.create_function("job_reference", 1, job_reference, deterministic=True)
    owned = [r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ) if any(col[1] == "owner" for col in con.execute("SELECT * FROM pragma_table_info(?)", (r[0],)))]
    result.update(
        missing_original=int(not scalar("SELECT count(*) FROM users WHERE id='legacy'")),
        unknown_owners=sum(scalar('SELECT count(*) FROM "' + table.replace('"', '""') +
                                  '" t WHERE ' + ('owner IS NOT NULL AND ' if table == 'tasks' else '') +
                                  'NOT EXISTS (SELECT 1 FROM users WHERE id=t.owner)')
                           for table in owned),
        foreign_metadata=scalar("SELECT count(*) FROM user_meta u JOIN jobs j ON job_reference(u.key)=j.id "
                                "WHERE j.source_id LIKE 'import:%' AND j.source_id<>'import:'||u.owner"),
        legacy_job_fields=scalar(f"SELECT count(*) FROM jobs j WHERE {_LEGACY}"),
        shadow_metadata=scalar(f"SELECT count(*) FROM meta WHERE {_SHADOW}", _GLOBAL),
        unverified_tokens=scalar("SELECT count(*) FROM token_df WHERE NOT EXISTS "
                                 "(SELECT 1 FROM meta WHERE key='token_df_public_total')"),
        shared_import_facts=scalar("SELECT count(*) " + _FACTS),
        conflicting_facts=scalar("SELECT count(*) " + _FACTS + " AND u.value<>m.value"),
        ambiguous_state=scalar(f"SELECT count(*) FROM jobs j WHERE j.source_id LIKE 'import:%' "
                               f"AND j.source_id<>'import:legacy' AND ({_LEGACY})"),
        unowned_imports=scalar("SELECT count(*) FROM jobs j WHERE j.source_id LIKE 'import:%' "
                               "AND NOT EXISTS (SELECT 1 FROM users WHERE 'import:'||id=j.source_id)"),
        foreign_rows=sum(scalar(f"SELECT count(*) FROM {table} t JOIN jobs j ON j.id=t.job_id "
                                "WHERE j.source_id LIKE 'import:%' AND j.source_id<>'import:'||t.owner")
                         for table in ("job_states", "documents", "feedback", "job_events")),
        task_diagnostics=scalar("SELECT count(*) FROM tasks WHERE status NOT IN ('queued','running') "
                                "AND (error IS NOT NULL OR result_json IS NOT NULL OR payload_json<>'{}')"),
        stale_scan_retries=int(_stale_retry(con) is not None),
        unfinished_tasks=scalar("SELECT count(*) FROM tasks WHERE status IN ('queued','running')"),
        session_records=scalar("SELECT count(*) FROM auth_sessions"),
        invitation_records=scalar("SELECT count(*) FROM meta WHERE key GLOB 'invite:*'"),
        absolute_history=scalar("SELECT count(*) FROM profile_versions WHERE path LIKE '/%'"),
        absolute_drafts=scalar("SELECT count(*) FROM user_meta WHERE key='consolidation_draft' AND value LIKE '/%'"),
    )
    return result


def _inspect_file(path: Path) -> dict:
    # immutable=1 never creates WAL sidecars. Do not ignore a WAL or rollback journal.
    for suffix in ("-wal", "-journal"):
        sidecar = Path(str(path) + suffix)
        if sidecar.is_symlink() or (sidecar.exists() and sidecar.stat().st_size):
            return {"needs_snapshot": 1}
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as con:
            con.execute("PRAGMA trusted_schema=OFF")
            return _database(con)
    except sqlite3.Error:
        return {"unreadable": 1}


def _files(root: Path):
    with os.scandir(root) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                yield from _files(Path(entry.path))
            else:
                yield Path(entry.path), entry.stat(follow_symlinks=False)


def _root(path: Path) -> Path:
    if path.is_symlink() or not path.is_dir():
        raise ValueError("invalid root")
    return path.resolve(strict=True)


def inventory(root: Path, *, check_text=False) -> dict:
    """Never include account names, paths, prompts, addresses, hashes or SQL values."""
    root = _root(root)
    counts, snapshots = Counter(), Counter()
    primary = None
    files = []
    for path, info in _files(root):
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            counts["linked_or_special"] += 1
            continue
        if check_text:
            files.append(path)
        parts = path.relative_to(root).parts
        counts["files"] += 1
        counts["group_or_other_bits"] += bool(info.st_mode & 0o077)
        if path.suffix in (".db", ".sqlite", ".sqlite3"):
            report = _inspect_file(path)
            if parts == ("app.db",):
                primary = report
            else:
                counts["database_snapshots"] += 1
                snapshots.update({k: v for k, v in report.items() if k != "schema"})
        if path.suffix in (".tgz", ".zip", ".gz"):
            counts["archives_for_review"] += 1
        if path.name == "bootstrap-accounts.json":
            counts["bootstrap_files"] += 1
        if "drafts" in parts and path.match("consolidation-*.txt"):
            counts["failed_replies"] += 1
        if "ai-log" in parts:
            counts["diagnostics"] += 1
        if parts[0] == "vacancy-readings":
            counts["shared_readings"] += 1
        if "vacancy-readings" in parts[1:]:
            counts["private_readings"] += 1
        if ".cv-previews" in parts or any(part.startswith(".pending-") for part in parts):
            counts["staging"] += 1
        if path.name in ("vacancies.npz", "vacancies.tmp.npz"):
            counts["legacy_indexes"] += 1
        if "http-cache" in parts:
            counts["http_cache"] += 1
        if path.suffix in (".pdf", ".docx", ".png", ".jpg", ".jpeg"):
            counts["documents_or_images"] += 1
        if "history" in parts or "drafts" in parts:
            counts["profile_history_or_drafts"] += 1
    report = {"files": dict(counts), "database": primary, "historical_database_totals": dict(snapshots)}
    if check_text:
        from deploy.private_text import scan
        report["overlap"] = scan(root, files, database=bool(primary and "legacy_job_fields" in primary))
    return report


def _migrate(con: sqlite3.Connection, root: Path) -> None:
    """Only on the backup copy, inside its transaction. Never replay a schema migration."""
    risk = _database(con)
    if risk.get("unsupported") or any(risk[k] for k in _BLOCKERS):
        raise ValueError("unsafe migration")
    if con.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("invalid references")
    members = root / "users"
    if members.exists():
        owners = {r[0] for r in con.execute("SELECT id FROM users WHERE id<>'legacy'")}
        for path in members.iterdir():
            if not path.is_dir() or path.name not in owners or path.name.startswith("."):
                raise ValueError("unassigned workspace")
    # Keep explicit newer state, including cleared votes and reset statuses.
    fields = ",".join(_FIELDS)
    updates = ",".join(f"{key}=coalesce(job_states.{key},excluded.{key})" for key in _FIELDS)
    con.execute(f"INSERT INTO job_states(owner,job_id,{fields}) SELECT 'legacy',id,{fields} "
                f"FROM jobs j WHERE ({_LEGACY}) AND ({_PUBLIC} OR j.source_id='import:legacy') "
                f"ON CONFLICT(owner,job_id) DO UPDATE SET {updates}")
    resets = ",".join(f"{key}={value}" for key, value in zip(_FIELDS, _DEFAULTS, strict=True))
    con.execute(f"UPDATE jobs AS j SET {resets} WHERE {_LEGACY}")
    con.execute("INSERT INTO user_meta(owner,key,value) SELECT substr(j.source_id,8),m.key,m.value "
                + _FACTS + " AND u.key IS NULL")
    con.execute("DELETE FROM meta WHERE key GLOB 'job_facts:*' AND key NOT IN "
                f"(SELECT 'job_facts:'||j.id FROM jobs j WHERE {_PUBLIC})")
    con.execute("DELETE FROM user_meta WHERE key GLOB 'job_facts:*' AND NOT EXISTS "
                "(SELECT 1 FROM jobs WHERE id=cast(substr(user_meta.key,11) AS INTEGER) "
                "AND 'job_facts:'||id=user_meta.key AND source_id='import:'||user_meta.owner)")
    con.execute(f"DELETE FROM meta WHERE {_SHADOW}", _GLOBAL)
    for table, field, folder, extra in (
        ("profile_versions", "path", "history", ""),
        ("user_meta", "value", "drafts", " AND key='consolidation_draft'"),
    ):
        for rowid, owner, raw in con.execute(f"SELECT rowid,owner,{field} FROM {table} WHERE {field}<>''" + extra).fetchall():
            relative = workspace_paths.profile_reference(raw, owner, folder)
            if not relative:
                raise ValueError("unrecognized historical reference")
            workspace = root if owner == "legacy" else root / "users" / owner
            if not (workspace / relative).is_file():
                raise ValueError("missing historical file")
            con.execute(f"UPDATE {table} SET {field}=? WHERE rowid=?", (relative, rowid))
    # Completed queue payloads and provider errors can quote inputs. Their status and
    # timing are useful for diagnosis, while the independent usage ledger owns billing.
    con.execute("UPDATE tasks SET payload_json='{}',result_json=NULL,error=NULL "
                "WHERE status NOT IN ('queued','running')")
    con.execute("DELETE FROM feedback_profiles")
    con.execute("DELETE FROM user_meta WHERE key IN ('taste_wish','rank_parts','rank_has_taste',"
                "'fit_calibration','queue_depth','queue_depth_digest','route_counts','top_wait') "
                "OR key GLOB 'clean_rank:*' OR key GLOB 'invite:*'")
    if con.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("invalid migrated references")


@contextmanager
def _offline(root: Path):
    for name in (*runtime_lock.LOCK_FILES.values(), "app.db", "app.db-wal", "app.db-shm", "app.db-journal"):
        path = root / name
        if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
            raise ValueError("unsafe file")
    with runtime_lock.exclusive_data_dir(root):
        if any(not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 for _, s in _files(root)):
            raise ValueError("links or special files require review")
        yield


def cancel_stale_scan_retry(root: Path) -> None:
    """Cancel only an identifiable abandoned shared retry. Keep both history rows."""
    root = _root(root)
    with _offline(root), closing(sqlite3.connect(
        (root / "app.db").as_uri() + "?mode=rw", uri=True, timeout=0
    )) as con, con:
        con.execute("PRAGMA trusted_schema=OFF")
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("BEGIN IMMEDIATE")
        if (con.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND tbl_name IN ('tasks','meta')").fetchone()
                or con.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                or con.execute("PRAGMA foreign_key_check").fetchone()):
            raise ValueError("unexpected database structure")
        risk = _database(con)
        if risk.get("unsupported") or any(risk[k] for k in _BLOCKERS if k != "unfinished_tasks"):
            raise ValueError("unsafe workspace")
        task = _stale_retry(con)
        if task is None:
            raise ValueError("no unambiguous stale scan retry")
        changed = con.execute("UPDATE tasks SET status='cancelled',finished_at=? WHERE id=? AND status='queued'",
                              (datetime.now(UTC).isoformat(), task))
        if changed.rowcount != 1:
            raise ValueError("queue changed")
        con.execute("UPDATE meta SET value='interrupted' WHERE key='scan_status' AND value='running'")


def clean_copy(root: Path, output: Path) -> dict:
    root = _root(root)
    parent = _root(output.parent)
    if parent.is_relative_to(root) or output.suffix != ".tgz" or output.exists() or output.is_symlink():
        raise ValueError("use a new archive outside the data folder")
    with _offline(root), tempfile.TemporaryDirectory(dir=parent, prefix=".migration-") as work:
        made = backup.backup(root, Path(work), "migration", 1, prepare=lambda con: _migrate(con, root))
        verified = backup.verify(made)
        os.link(made, output)  # publish without replacing even a concurrently created file
        return verified


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--runtime", type=Path)
    parser.add_argument("--seed", type=Path)
    parser.add_argument("--check-text", action="store_true", help="Compare private profile lines with trusted local outputs")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--clean-copy", type=Path, metavar="NEW.tgz")
    action.add_argument("--cancel-stale-scan-retry", action="store_true",
                        help="Offline only. Cancel a lone, unstarted shared scan retry older than 30 days in place")
    args = parser.parse_args(argv)
    try:
        report = {name: inventory(root, check_text=args.check_text and name != "seed") for name, root in (
            ("data", args.data), ("runtime", args.runtime), ("seed", args.seed)
        ) if root is not None}
        print(json.dumps(report, sort_keys=True))
        if args.cancel_stale_scan_retry:
            cancel_stale_scan_retry(args.data)
            print(json.dumps({"cancelled_stale_scan_retries": 1}))
        if args.clean_copy:
            print(json.dumps({"verified": clean_copy(args.data, args.clean_copy)}))
        return 0
    except Exception as exc:
        print(f"Privacy check stopped ({type(exc).__name__}). Check locks, layout, schema and ownership.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
