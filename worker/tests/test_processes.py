"""Real worker processes: killed mid-job, crashing, signalled and misconfigured."""

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import add_job, dead_entries, pending, wait_until
from worker_process import COMPLETED_KEY, STARTED_KEY

TESTS = Path(__file__).resolve().parent
WORKER = TESTS.parent

posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="Windows cannot deliver SIGTERM to another process")


@pytest.fixture
def spawn(client, tmp_path):
    client.delete(STARTED_KEY, COMPLETED_KEY)
    processes = []

    def start(args, env=None):
        log = tmp_path / f"process-{len(processes)}.log"
        with log.open("wb") as output:
            process = subprocess.Popen(
                [sys.executable, *map(str, args)], cwd=WORKER,
                env={**os.environ, **(env or {})},
                stdout=output, stderr=subprocess.STDOUT)
        process.log = log
        processes.append(process)
        return process

    yield start

    for process in processes:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
    client.delete(STARTED_KEY, COMPLETED_KEY)


def records(client, key):
    return [json.loads(item) for item in client.lrange(key, 0, -1)]


def log_lines(process):
    return [json.loads(line) for line in process.log.read_text("utf-8").splitlines()]


def test_job_of_a_killed_worker_is_redelivered_and_completed(client, redis_url, spawn):
    _, job = add_job(client)
    victim = spawn([TESTS / "worker_process.py", "hang", redis_url, "worker-1"])
    [started] = wait_until(lambda: records(client, STARTED_KEY), message="job start")

    # The PID the worker reported: on Windows the venv python.exe is a launcher.
    os.kill(started["pid"], getattr(signal, "SIGKILL", signal.SIGTERM))
    victim.wait(timeout=10)

    assert records(client, COMPLETED_KEY) == []
    [left] = pending(client)
    assert (left["consumer"], left["times_delivered"]) == (b"worker-1", 1)

    spawn([TESTS / "worker_process.py", "complete", redis_url, "worker-2"])
    [done] = wait_until(lambda: records(client, COMPLETED_KEY), message="completion")
    wait_until(lambda: not pending(client), message="ack")

    assert done["worker"] == "worker-2"
    assert done["delivery_id"] == job["delivery_id"]
    assert done["deliveries"] == 2
    assert dead_entries(client) == []


def test_job_that_crashes_the_process_is_not_run_a_fourth_time(client, redis_url, spawn):
    _, job = add_job(client)

    for attempt in range(1, 4):
        process = spawn([TESTS / "worker_process.py", "crash", redis_url, "worker"])
        assert process.wait(timeout=20) == 70
        assert len(records(client, STARTED_KEY)) == attempt

    assert dead_entries(client) == []
    spawn([TESTS / "worker_process.py", "crash", redis_url, "worker"])
    [dead] = wait_until(lambda: dead_entries(client), message="dead letter")

    assert [r["deliveries"] for r in records(client, STARTED_KEY)] == [1, 2, 3]
    assert json.loads(dead[b"payload"]) == job
    assert b"attempt limit" in dead[b"error"]
    assert not pending(client)


@posix_only
def test_main_processes_a_job_and_exits_cleanly_on_sigterm(client, redis_url, spawn):
    _, job = add_job(client)
    process = spawn([WORKER / "main.py"], env={"REDIS_URL": redis_url})
    wait_until(lambda: "job completed" in process.log.read_text("utf-8"), message="job")

    process.send_signal(signal.SIGTERM)

    assert process.wait(timeout=10) == 0
    lines = log_lines(process)
    assert lines[-1]["msg"] == "worker stopped"
    job_lines = [line for line in lines if "entry_id" in line]
    assert job_lines
    assert all(line["delivery_id"] == job["delivery_id"] for line in job_lines)


def test_main_logs_json_and_processes_a_job(client, redis_url, spawn):
    _, job = add_job(client)
    process = spawn([WORKER / "main.py"], env={"REDIS_URL": redis_url})

    wait_until(lambda: "job completed" in process.log.read_text("utf-8"), message="job")
    wait_until(lambda: not pending(client), message="ack")

    completed = [line for line in log_lines(process) if line["msg"] == "job completed"]
    assert completed[0]["delivery_id"] == job["delivery_id"]
    assert completed[0]["level"] == "INFO"


@pytest.mark.parametrize("url", [
    "",
    "http://user:hunter2hunter2@localhost:6379",
    "redis://user:hunter2hunter2@localhost:notaport/0",
    "redis://user:hunter2hunter2@localhost:6379/0?socket_timeout=soon",
])
def test_main_rejects_a_bad_redis_url_without_echoing_it(spawn, url):
    process = spawn([WORKER / "main.py"], env={"REDIS_URL": url})

    assert process.wait(timeout=20) == 1
    output = process.log.read_text("utf-8")
    assert "hunter2" not in output
    assert log_lines(process)[-1]["level"] == "ERROR"
