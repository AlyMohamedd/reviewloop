"""Real worker processes: killed mid-job, crashing, signalled and misconfigured."""

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import (add_job, dead_entries, pending, wait_for_exit, wait_for_log,
                      wait_for_process, wait_until_ready)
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
    wait_until_ready(victim)
    [started] = wait_for_process(victim, lambda: records(client, STARTED_KEY), "job start")

    # The PID the worker reported: on Windows the venv python.exe is a launcher.
    os.kill(started["pid"], getattr(signal, "SIGKILL", signal.SIGTERM))
    victim.wait(timeout=10)

    assert records(client, COMPLETED_KEY) == []
    [left] = pending(client)
    assert (left["consumer"], left["times_delivered"]) == (b"worker-1", 1)

    second = spawn([TESTS / "worker_process.py", "complete", redis_url, "worker-2"])
    wait_until_ready(second)
    [done] = wait_for_process(second, lambda: records(client, COMPLETED_KEY), "completion")
    wait_for_process(second, lambda: not pending(client), "ack")

    assert done["worker"] == "worker-2"
    assert done["delivery_id"] == job["delivery_id"]
    assert done["deliveries"] == 2
    assert dead_entries(client) == []


def test_job_that_crashes_the_process_is_not_run_a_fourth_time(client, redis_url, spawn):
    _, job = add_job(client)

    for attempt in range(1, 4):
        process = spawn([TESTS / "worker_process.py", "crash", redis_url, "worker"])
        assert wait_for_exit(process) == 70
        assert len(records(client, STARTED_KEY)) == attempt

    assert dead_entries(client) == []
    last = spawn([TESTS / "worker_process.py", "crash", redis_url, "worker"])
    wait_until_ready(last)
    [dead] = wait_for_process(last, lambda: dead_entries(client), "dead letter")

    assert [r["deliveries"] for r in records(client, STARTED_KEY)] == [1, 2, 3]
    assert json.loads(dead[b"payload"]) == job
    assert b"attempt limit" in dead[b"error"]
    assert not pending(client)


@posix_only
def test_main_processes_a_job_and_exits_cleanly_on_sigterm(client, redis_url, spawn):
    _, job = add_job(client)
    process = spawn([WORKER / "main.py"], env={"REDIS_URL": redis_url})
    wait_until_ready(process)
    wait_for_log(process, "job completed", "the job")

    process.send_signal(signal.SIGTERM)

    assert wait_for_exit(process, timeout=10) == 0
    lines = log_lines(process)
    assert lines[-1]["msg"] == "worker stopped"
    job_lines = [line for line in lines if "entry_id" in line]
    assert job_lines
    assert all(line["delivery_id"] == job["delivery_id"] for line in job_lines)


def test_main_logs_json_and_processes_a_job(client, redis_url, spawn):
    _, job = add_job(client)
    process = spawn([WORKER / "main.py"], env={"REDIS_URL": redis_url})

    wait_until_ready(process)
    wait_for_log(process, "job completed", "the job")
    wait_for_process(process, lambda: not pending(client), "ack")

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

    assert wait_for_exit(process) == 1
    output = process.log.read_text("utf-8")
    assert "hunter2" not in output
    assert log_lines(process)[-1]["level"] == "ERROR"


def test_a_worker_that_exits_before_it_is_ready_fails_at_once_and_shows_its_output(spawn):
    process = spawn(["-c", "print('boom: cannot start'); raise SystemExit(3)"])

    with pytest.raises(AssertionError) as failed:
        wait_until_ready(process)

    assert "exited with 3" in str(failed.value)
    assert "boom: cannot start" in str(failed.value)


def test_a_worker_that_never_becomes_ready_fails_with_its_output(spawn):
    process = spawn(["-c", "import time; print('still importing', flush=True); time.sleep(60)"])

    with pytest.raises(AssertionError) as failed:
        wait_for_log(process, "worker started", "the worker to start", timeout=1.5)

    assert "timed out after 1.5s" in str(failed.value)
    assert "still running" in str(failed.value)
    assert "still importing" in str(failed.value)


SECRET_KEY = "AIzaSyTest-not-a-real-key_0123456789abcd"


@pytest.mark.parametrize("env, words", [
    ({"REVIEW_PROVIDER": "gemini"}, "GEMINI_API_KEY is empty or not set"),
    ({"REVIEW_PROVIDER": "claude", "GEMINI_API_KEY": SECRET_KEY}, "ANTHROPIC_API_KEY"),
    ({"REVIEW_PROVIDER": "gemni", "GEMINI_API_KEY": SECRET_KEY}, "not a known provider"),
    ({"REVIEW_PROVIDER": "gemini", "GEMINI_API_KEY": SECRET_KEY, "GEMINI_MODEL": "a b"},
     "GEMINI_MODEL"),
    ({"REVIEW_PROVIDER": "gemini", "GEMINI_API_KEY": "has a space " + SECRET_KEY},
     "GEMINI_API_KEY has characters"),
])
def test_main_stops_with_a_clear_message_on_a_bad_reviewer_setting(
        client, redis_url, spawn, env, words):
    process = spawn([WORKER / "main.py"], env={"REDIS_URL": redis_url, **env})

    assert wait_for_exit(process) == 1
    output = process.log.read_text("utf-8")
    assert words in output
    assert SECRET_KEY not in output and "has a space" not in output
    assert "worker started" not in output  # nothing was consumed
    assert log_lines(process)[-1]["level"] == "ERROR"


def test_main_starts_with_gemini_and_never_logs_the_key(client, redis_url, spawn):
    process = spawn([WORKER / "main.py"], env={
        "REDIS_URL": redis_url, "REVIEW_PROVIDER": "gemini", "GEMINI_API_KEY": SECRET_KEY,
        "GEMINI_MODEL": "gemini-3.6-flash"})

    wait_until_ready(process)

    output = process.log.read_text("utf-8")
    [chosen] = [line for line in log_lines(process) if line["msg"] == "using the Gemini reviewer"]
    assert chosen["model"] == "gemini-3.6-flash" and chosen["provider"] == "gemini"
    assert SECRET_KEY not in output
