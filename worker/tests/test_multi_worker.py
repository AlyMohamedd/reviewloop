"""M4-07: several workers on one consumer group (real Redis, a fake poster, no network)."""

import threading
import time

from conftest import Running, add_job, dead_entries, make_consumer, pending
from consumer import JOB_STREAM, Stop
from jobs import parse_job


class FakePoster:
    """What the handler does to a pull request: one comment per (repository, pull request, commit)."""

    def __init__(self, work_seconds=0.01):
        self.lock = threading.Lock()
        self.comments = []
        self.by_worker = {}
        self.work_seconds = work_seconds

    def handler_for(self, worker):
        def handle(job):
            time.sleep(self.work_seconds)  # long enough for the others to take the next jobs
            with self.lock:
                self.comments.append((job.repo, job.pr_number, job.head_sha))
                self.by_worker[worker] = self.by_worker.get(worker, 0) + 1
        return handle


def wait_until(condition, seconds=30):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


def test_three_workers_process_every_job_exactly_once(client):
    poster = FakePoster()
    total = 60
    for number in range(total):
        add_job(client, repo=f"org/repo{number % 7}", pr_number=number + 1, head_sha=f"{number + 1:040x}")
    workers = [make_consumer(client, poster.handler_for(f"w{i}"), name=f"w{i}") for i in range(3)]
    for worker in workers:
        worker.ensure_group()
    runs = [Running(w) for w in workers]
    for run in runs:
        run.__enter__()
    try:
        assert wait_until(lambda: len(poster.comments) >= total), f"only {len(poster.comments)} of {total} done"
        time.sleep(0.3)  # time for a duplicate to show up, if there were going to be one
    finally:
        for run in runs:
            run.__exit__(None, None, None)

    # Every job once: one comment per pull request, no double.
    assert len(poster.comments) == total
    assert len(set(poster.comments)) == total
    # The work really was shared, not done by one worker while the others idled.
    assert len(poster.by_worker) == 3 and min(poster.by_worker.values()) >= 5, poster.by_worker
    # Nothing left behind.
    assert pending(client) == []
    assert dead_entries(client) == []


def test_a_job_is_delivered_to_one_worker_only(client):
    # Direct: two consumers each read once; they get different entries.
    for number in range(2):
        add_job(client, pr_number=number + 1, head_sha=f"{number + 1:040x}")
    seen = []
    first = make_consumer(client, lambda job: seen.append(("a", job.pr_number)), name="a")
    second = make_consumer(client, lambda job: seen.append(("b", job.pr_number)), name="b")
    first.ensure_group()
    first.run_once(Stop())
    second.run_once(Stop())
    assert sorted(n for _, n in seen) == [1, 2]
    assert {w for w, _ in seen} == {"a", "b"}


def test_a_worker_that_stops_finishes_its_job_and_the_others_carry_on(client):
    """SIGTERM semantics: the stop is honoured after the current job; its job is acked, not lost."""
    poster = FakePoster(work_seconds=0.2)
    for number in range(12):
        add_job(client, pr_number=number + 1, head_sha=f"{number + 1:040x}")
    stopping = make_consumer(client, poster.handler_for("stopping"), name="stopping")
    staying = make_consumer(client, poster.handler_for("staying"), name="staying")
    stopping.ensure_group()
    with Running(staying):
        with Running(stopping) as running:
            assert wait_until(lambda: poster.by_worker.get("stopping", 0) >= 1)
            running.stop.request()
            running.thread.join(timeout=15)
            assert not running.thread.is_alive()
        assert wait_until(lambda: len(poster.comments) >= 12)
        time.sleep(0.3)
    assert len(poster.comments) == 12 and len(set(poster.comments)) == 12
    # Nothing was left half done by the worker that stopped.
    assert pending(client) == []
    assert dead_entries(client) == []
    assert parse_job and JOB_STREAM
