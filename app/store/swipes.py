"""Save a quick-start answer and its one-step undo marker atomically."""

import json

from .. import tenancy
from .connection import connect
from .job_state import record_vote


def answer_swipe(job_id: int, answer: str, queue: list[int]) -> bool:
    owner = tenancy.user_id()
    with connect() as con:
        con.execute("BEGIN IMMEDIATE")
        state = dict(con.execute(
            "SELECT key,value FROM user_meta WHERE owner=? AND key IN ('start_swipe','start_swipe_done','last_swipe')",
            (owner,),
        ).fetchall())
        current = json.loads(state.get("start_swipe") or "[]")
        if [item for item in current if item in queue] != queue:
            return False
        done = int(state.get("start_swipe_done") or 0)
        event = con.execute(
            "SELECT max(id) FROM feedback WHERE owner=? AND job_id=?", (owner, job_id)
        ).fetchone()[0]
        if answer == "undo":
            last = json.loads(state.get("last_swipe") or "{}")
            if last.get("job") != job_id or job_id in current or last.get("event") != event:
                return False
            if last["voted"]:
                record_vote(con, job_id, 0)
            updated, done, marker = [job_id, *queue], max(0, done - 1), ""
        else:
            if not queue or job_id != queue[0] or answer not in ("ja", "nee", "overslaan"):
                return False
            voted = answer != "overslaan"
            if voted:
                if con.execute("SELECT 1 FROM job_states WHERE owner=? AND job_id=? AND vote!=0",
                               (owner, job_id)).fetchone():
                    return False
                record_vote(con, job_id, 1 if answer == "ja" else -1)
                event = con.execute("SELECT last_insert_rowid()").fetchone()[0]
            updated, done = queue[1:], done + 1
            marker = json.dumps({"job": job_id, "voted": voted, "event": event})
        con.executemany(
            "INSERT OR REPLACE INTO user_meta(owner,key,value) VALUES(?,?,?)",
            [(owner, "start_swipe", json.dumps(updated)), (owner, "start_swipe_done", str(done)),
             (owner, "last_swipe", marker)],
        )
        return True
