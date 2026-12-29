from app import store, tasks


def test_recover_failed_completion_without_running_handler_twice(monkeypatch):
    calls = []
    monkeypatch.setattr(tasks, "_UNFINISHED", set())
    monkeypatch.setitem(tasks._HANDLERS, "index", lambda task: calls.append(task["id"]))
    task_id = tasks.enqueue("index", owner=None)
    with store.connect() as con:
        con.execute("CREATE TRIGGER reject_terminal BEFORE UPDATE ON tasks "
                    "WHEN NEW.status IN ('error','done') BEGIN SELECT RAISE(FAIL,'locked'); END")
    assert tasks.run_one()
    tasks._retry_terminal_writes()
    assert tasks.get(task_id)["status"] == "running"
    with store.connect() as con:
        con.execute("DROP TRIGGER reject_terminal")
    other = tasks.enqueue("scan", owner=None)
    assert tasks.claim_next()["id"] == other
    tasks._retry_terminal_writes()
    tasks._retry_terminal_writes()
    assert tasks.get(task_id)["status"] == "error"
    assert tasks.get(other)["status"] == "running"
    assert not tasks._UNFINISHED
    assert calls == [task_id]
