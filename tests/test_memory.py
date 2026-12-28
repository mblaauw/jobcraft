"""Whole-catalogue passes take turns and hand memory back, so the worker fits its limit."""

from __future__ import annotations

import threading
import time

from test_jobs_page import client  # noqa: F401

from app import memory, ranking, tasks


def test_catalogue_passes_take_turns_and_may_nest(monkeypatch):
    monkeypatch.setattr(memory, "_task_threads", memory._task_threads)
    released = []
    monkeypatch.setattr(memory, "release", lambda: released.append(1))
    inside, overlap = [], []

    def pass_():
        memory.mark_task_thread()
        with memory.catalogue():  # noqa: SIM117 - the nesting is what is tested
            with memory.catalogue():  # a re-rank runs the routed pass inside itself
                inside.append(1)
                if len(inside) > 1:
                    overlap.append(1)
                time.sleep(0.05)
                inside.pop()

    threads = [threading.Thread(target=pass_) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert overlap == []
    assert len(released) == 6  # after every pass, nested ones included


def test_a_request_thread_never_waits_behind_a_task_pass(monkeypatch):
    monkeypatch.setattr(memory, "_task_threads", memory._task_threads)
    held, done = threading.Event(), threading.Event()
    finished = []

    def task_pass():
        memory.mark_task_thread()
        with memory.catalogue():
            held.set()
            done.wait(2)

    def request():
        with memory.catalogue():  # APP_ROLE=all: web and worker share the process
            finished.append(1)

    worker = threading.Thread(target=task_pass)
    worker.start()
    held.wait(2)
    web = threading.Thread(target=request)
    web.start()
    web.join(1)
    assert finished == [1]  # while the task still holds its turn
    done.set()
    worker.join()


def test_without_task_threads_requests_take_turns(monkeypatch):
    """A web-only process (APP_ROLE=web) has no task threads: its requests take turns."""
    monkeypatch.setattr(memory, "_task_threads", False)
    held, done = threading.Event(), threading.Event()
    finished = []

    def first():
        with memory.catalogue():
            held.set()
            done.wait(2)

    def second():
        with memory.catalogue():
            finished.append(1)

    a = threading.Thread(target=first)
    a.start()
    held.wait(2)
    b = threading.Thread(target=second)
    b.start()
    b.join(0.3)
    assert finished == []  # waits for its turn
    done.set()
    a.join()
    b.join(2)
    assert finished == [1]


def test_the_worker_threads_mark_themselves(monkeypatch):
    monkeypatch.setattr(memory, "_task_threads", memory._task_threads)  # restored afterwards
    seen = []
    tasks.handler("memory-mark")(lambda task: seen.append(getattr(memory._thread, "task", False)) or {})
    tasks.enqueue("memory-mark", owner=None, dedupe_key="memory-mark")
    tasks.start_workers(1)
    try:
        deadline = time.time() + 5
        while not seen and time.time() < deadline:
            time.sleep(0.05)
    finally:
        tasks.stop_workers()
    assert seen == [True]


def test_release_is_safe_where_libc_cannot_trim(monkeypatch):
    monkeypatch.setattr(memory, "_libc", None)
    memory.release()


def test_every_task_hands_its_memory_back(monkeypatch):
    released = []
    monkeypatch.setattr(memory, "release", lambda: released.append(1))
    tasks.handler("memory-probe")(lambda task: {})
    tasks.enqueue("memory-probe", owner=None, dedupe_key="memory-probe")
    tasks.handler("memory-fail")(lambda task: 1 / 0)
    tasks.enqueue("memory-fail", owner=None, dedupe_key="memory-fail")
    assert tasks.run_one() and tasks.run_one()
    assert released == [1, 1]  # a failing task too


def test_rerank_routes_without_a_second_walk(monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("rerank reread the catalogue")

    monkeypatch.setattr(ranking, "matching_batches", unexpected)
    monkeypatch.setattr(ranking, "routed", unexpected)
    monkeypatch.setattr(ranking.profile, "profile_exists", lambda: True)
    ranking.rerank_all({}, {}, "digest")
    assert ranking.store.meta_get("queue_depth_digest") == "digest"


def test_a_page_hands_its_memory_back_but_polls_and_files_do_not(client, monkeypatch):  # noqa: F811
    trimmed = []
    monkeypatch.setattr(memory, "release", lambda: trimmed.append(1))

    def settled(expected: int) -> bool:
        deadline = time.monotonic() + 2
        while len(trimmed) < expected and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.05)  # and nothing more arrives
        return len(trimmed) == expected

    assert client.get("/jobs").status_code == 200
    assert settled(1)
    client.get("/healthz")
    client.get("/api/werk")
    client.get("/static/ui.js")
    assert settled(1)


def test_requests_during_a_trim_wait_for_nothing_and_get_one_more_trim(monkeypatch):
    started, release_gate = threading.Event(), threading.Event()
    calls = []

    def slow_release():
        calls.append(1)
        started.set()
        release_gate.wait(2)

    monkeypatch.setattr(memory, "release", slow_release)
    first = threading.Thread(target=memory._release_unless_running)
    first.start()
    assert started.wait(2)
    memory._release_unless_running()  # both return at once: nobody waits behind a trim
    memory._release_unless_running()
    assert calls == [1]
    release_gate.set()
    first.join(2)
    assert calls == [1, 1]  # one more for what they freed, not one each
    memory._release_unless_running()
    assert calls == [1, 1, 1]
