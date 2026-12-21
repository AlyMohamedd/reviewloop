"""The verdict of a load test run (ticket M4-08), from what the system recorded.

    python check_run.py SUMMARY.json RUN_ID OUT.json --before B1.txt [B2.txt ...] --after A1.txt [...] --logs L1.log [...]

SUMMARY.json is k6's summary. B*.txt and A*.txt are /metrics of every worker
before and after the run, L*.log the workers' logs. Fails (exit 1) unless:
  - every accepted webhook (202) became exactly one finished job,
  - no job was lost: nothing pending, nothing unread, the dead stream unchanged,
  - no review was logged twice, and none for a delivery k6 did not send,
  - k6's own thresholds held.
"""

import json
import re
import sys

SAMPLE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})? ([-+0-9.eE]+|NaN|\+Inf|-Inf)$")


def samples(text):
    out = {}
    for line in text.splitlines():
        match = SAMPLE.match(line)
        if match:
            out[match.group(1) + (match.group(2) or "")] = float(match.group(3))
    return out


def total(texts, key):
    return sum(samples(text).get(key, 0.0) for text in texts)


def biggest(texts, key):
    return max((samples(text).get(key, 0.0) for text in texts), default=0.0)


def main(argv):
    summary_path, run_id, out_path = argv[1:4]
    groups, current = {"--before": [], "--after": [], "--logs": []}, None
    for arg in argv[4:]:
        if arg in groups:
            current = arg
        elif current:
            groups[current].append(arg)
    before = [open(p, encoding="utf-8").read() for p in groups["--before"]]
    after = [open(p, encoding="utf-8").read() for p in groups["--after"]]
    logs = [open(p, encoding="utf-8", errors="replace").read() for p in groups["--logs"]]
    summary = json.load(open(summary_path, encoding="utf-8"))

    def metric(name):
        return summary["metrics"].get(name, {}).get("values", {})

    sent = int(metric("http_reqs").get("count", 0))
    accepted = int(metric("lt_accepted").get("count", 0))
    other = int(metric("lt_other_status").get("count", 0))

    done_key = 'reviewloop_worker_jobs_total{result="done"}'
    done = int(total(after, done_key) - total(before, done_key))
    retried = int(total(after, 'reviewloop_worker_jobs_total{result="retried"}')
                  - total(before, 'reviewloop_worker_jobs_total{result="retried"}'))
    dead_new = int(biggest(after, "reviewloop_dead_stream_length") - biggest(before, "reviewloop_dead_stream_length"))
    backlog = int(biggest(after, "reviewloop_queue_backlog_entries"))
    pending = int(biggest(after, "reviewloop_queue_pending_entries"))
    oldest = biggest(after, "reviewloop_queue_oldest_pending_age_seconds")

    # One dry-run review line per delivery this run sent.
    message = "dry run: review comment not posted"
    seen, foreign = {}, 0
    for text in logs:
        for line in text.splitlines():
            if message not in line:
                continue
            try:
                delivery = json.loads(line[line.index("{"):]).get("delivery_id", "")
            except ValueError:
                continue
            if delivery.startswith(f"lt-{run_id}-"):
                seen[delivery] = seen.get(delivery, 0) + 1
            else:
                foreign += 1
    duplicates = sum(1 for n in seen.values() if n > 1)

    thresholds = []
    for name, entry in summary["metrics"].items():
        for expression, result in (entry.get("thresholds") or {}).items():
            thresholds.append({"metric": name, "threshold": expression, "ok": bool(result.get("ok", result)) if isinstance(result, dict) else bool(result)})
    failed_thresholds = [t for t in thresholds if not t["ok"]]
    duration = metric("http_req_duration")

    problems = []
    if accepted == 0:
        problems.append("no webhook was accepted")
    if other:
        problems.append(f"{other} request(s) did not get 202")
    if sent != accepted + other:
        problems.append(f"k6 counted {sent} requests but {accepted} accepted + {other} other")
    if done != accepted:
        problems.append(f"{accepted} webhooks accepted but {done} jobs finished (lost or still running)")
    if len(seen) != accepted:
        problems.append(f"{accepted} accepted but {len(seen)} deliveries have a logged review")
    if duplicates:
        problems.append(f"{duplicates} deliveries were reviewed more than once")
    if dead_new:
        problems.append(f"{dead_new} job(s) were dead-lettered")
    if backlog or pending:
        problems.append(f"the queue did not drain: backlog {backlog}, pending {pending}")
    if failed_thresholds:
        problems.append("k6 thresholds failed: " + ", ".join(f"{t['metric']} {t['threshold']}" for t in failed_thresholds))

    result = {
        "run_id": run_id, "requests": sent, "accepted": accepted, "other_status": other,
        "jobs_done": done, "jobs_retried": retried, "dead_lettered": dead_new,
        "deliveries_reviewed": len(seen), "deliveries_reviewed_twice": duplicates,
        "queue_backlog_at_end": backlog, "queue_pending_at_end": pending,
        "oldest_pending_age_seconds_at_end": oldest, "unrelated_review_lines": foreign,
        "latency_ms": {k: round(v, 2) for k, v in duration.items() if k in ("avg", "med", "p(90)", "p(95)", "p(99)", "max")},
        "thresholds": thresholds, "problems": problems, "passed": not problems,
    }
    json.dump(result, open(out_path, "w", encoding="utf-8"), indent=2)
    print(f"requests {sent}, accepted {accepted}, jobs done {done}, reviewed once {len(seen) - duplicates}, "
          f"dead {dead_new}, backlog at end {backlog}")
    for problem in problems:
        print("PROBLEM:", problem)
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
