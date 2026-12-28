"""SQLite recovery operations."""
from __future__ import annotations

import json

from .connection import connect


def recover_interrupted_work() -> None:
    """Repair interrupted work. A queued task has not started yet and still owns its status."""
    with connect() as con:
        con.execute(
            "UPDATE meta SET value='interrupted' WHERE key='scan_status' AND value='running' "
            "AND NOT EXISTS (SELECT 1 FROM tasks WHERE owner IS NULL AND kind='scan' AND status='queued')"
        )
        con.execute(
            "UPDATE user_meta SET value='interrupted' WHERE key IN ('bootstrap_status','match_status') "
            "AND value='running' AND NOT EXISTS (SELECT 1 FROM tasks WHERE owner=user_meta.owner "
            "AND status='queued' AND kind=CASE user_meta.key WHEN 'bootstrap_status' THEN 'consolidate' ELSE 'match' END)"
        )
        queued_documents = {
            (row["owner"], f"doc_status:{row['job_id']}")
            for row in con.execute(
                "SELECT owner, json_extract(payload_json, '$.job_id') AS job_id FROM tasks "
                "WHERE status='queued' AND kind='document' AND json_valid(payload_json)"
            )
        }
        for row in con.execute(
            "SELECT owner,key,value FROM user_meta WHERE key LIKE 'doc_status:%'"
        ).fetchall():
            if (row["owner"], row["key"]) in queued_documents:
                continue
            try:
                state = json.loads(row["value"])
            except (ValueError, TypeError):
                continue
            if isinstance(state, dict) and state.get("state") == "running":
                state.update(
                    state="error",
                    error="Genereren is onderbroken door een herstart. Probeer opnieuw.",
                )
                con.execute(
                    "UPDATE user_meta SET value=? WHERE owner=? AND key=?",
                    (json.dumps(state), row["owner"], row["key"]),
                )

