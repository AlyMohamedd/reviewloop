"""Tests for the load test verdict (ticket M4-08): python scripts/loadtest/test_check_run.py

Builds small fake summaries, metrics and logs and checks that check_run.py
passes a clean run and fails each way a run can go wrong. No Docker, no network.
"""

import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "check_run.py")
RUN = "r1"


def metrics(done=0, retried=0, dead=0, backlog=0, pending=0):
    return (
        f'reviewloop_worker_jobs_total{{result="done"}} {done}\n'
        f'reviewloop_worker_jobs_total{{result="retried"}} {retried}\n'
        f"reviewloop_dead_stream_length {dead}\n"
        f"reviewloop_queue_backlog_entries {backlog}\n"
        f"reviewloop_queue_pending_entries {pending}\n"
        "reviewloop_queue_oldest_pending_age_seconds 0\n"
    )


def summary(sent=3, accepted=3, other=0, ok=True):
    return {"metrics": {
        "http_reqs": {"values": {"count": sent}},
        "lt_accepted": {"values": {"count": accepted}},
        "lt_other_status": {"values": {"count": other}},
        "http_req_duration": {"values": {"avg": 5, "p(95)": 9, "max": 12}, "thresholds": {"p(95)<500": {"ok": ok}}},
    }}


def line(delivery):
    return json.dumps({"msg": "dry run: review comment not posted", "delivery_id": delivery}) + "\n"


def run(**case):
    with tempfile.TemporaryDirectory() as tmp:
        def write(name, text):
            path = os.path.join(tmp, name)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(text)
            return path
        summary_path = write("s.json", json.dumps(case.get("summary", summary())))
        before = write("b.txt", metrics())
        after = write("a.txt", metrics(**case.get("after", {"done": 3})))
        deliveries = case.get("deliveries", [f"lt-{RUN}-{n}" for n in range(3)])
        log = write("w.log", "".join(line(d) for d in deliveries))
        out = os.path.join(tmp, "out.json")
        done = subprocess.run(
            [sys.executable, "-I", SCRIPT, summary_path, RUN, out, "--before", before, "--after", after, "--logs", log],
            capture_output=True, text=True)
        return done.returncode, done.stdout


def expect(name, code, text, want_code, want_text=""):
    good = code == want_code and want_text in text
    print(("ok: " if good else "FAIL: ") + name + ("" if good else f" (exit {code}, wanted {want_code}; output: {text.strip()})"))
    return good


def main():
    results = [
        expect("a clean run passes", *run(), 0),
        expect("a lost job fails", *run(after={"done": 2}), 1, "jobs finished"),
        expect("a job reviewed twice fails", *run(deliveries=[f"lt-{RUN}-0", f"lt-{RUN}-0", f"lt-{RUN}-1", f"lt-{RUN}-2"]), 1, "more than once"),
        expect("a missing review line fails", *run(deliveries=[f"lt-{RUN}-0", f"lt-{RUN}-1"]), 1, "logged review"),
        expect("a dead-lettered job fails", *run(after={"done": 3, "dead": 1}), 1, "dead-lettered"),
        expect("a queue that did not drain fails", *run(after={"done": 3, "backlog": 2}), 1, "did not drain"),
        expect("a pending entry fails", *run(after={"done": 3, "pending": 1}), 1, "did not drain"),
        expect("a non-202 answer fails", *run(summary=summary(sent=3, accepted=2, other=1), after={"done": 2},
                                              deliveries=[f"lt-{RUN}-0", f"lt-{RUN}-1"]), 1, "did not get 202"),
        expect("a failed k6 threshold fails", *run(summary=summary(ok=False)), 1, "thresholds failed"),
        expect("a review of someone else's delivery is not counted for this run",
               *run(deliveries=[f"lt-{RUN}-0", f"lt-{RUN}-1", f"lt-{RUN}-2", "lt-other-9"]), 0),
    ]
    if all(results):
        print("LOAD TEST VERDICT TESTS PASSED")
        return 0
    print("LOAD TEST VERDICT TESTS FAILED")
    return 1


if __name__ == "__main__":
    sys.exit(main())
