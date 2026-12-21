# Load test (ticket M4-08)

Signed `pull_request` webhooks against the gateway of the local Compose stack, with [k6](https://k6.io) from a pinned image (pinned in `scripts/loadtest/Dockerfile`, which Dependabot watches). **Local only, not in CI** (CI only runs `k6 inspect` on the script, through `test-guard.sh`).

```bash
docker compose up -d --build        # defaults: stub reviewer, dry run
bash scripts/loadtest/run.sh smoke  # 3 requests
bash scripts/loadtest/run.sh all    # ramp (to 100/s), spike (300/s for 10 s), soak (20/s for 60 s)
```

Profiles: `smoke`, `ramp`, `spike`, `soak`, `all`. `P95_MS` (default 500) is the gate on the 95th-percentile latency; `DRAIN_SECONDS` (default 120) is how long to wait for the queue to empty.

## It only talks to this machine

`TARGET` must be exactly `http://127.0.0.1:<port>`; `run.sh` refuses anything else (exit 2) before it looks at Docker, and the k6 script refuses on its own. `localhost`, other loopback spellings, user-info tricks and every other host are refused. It also refuses to run unless every worker is in dry run with no GitHub, Claude or Gemini credentials (the pull requests are made up). `bash scripts/loadtest/test-guard.sh` tests all of this, and `python scripts/loadtest/test_check_run.py` tests the verdict.

## What counts as passing

From the workers' own metrics and logs, not from k6 alone: every webhook was answered 202; as many jobs finished as were accepted; each delivery has exactly one logged review; none was dead-lettered; nothing is left in the queue (backlog 0, pending 0); the k6 thresholds held. The verdict is written to `logs/loadtest-<run>.json` (git ignores `logs/`).

Requests carry only generated ids (`lt-<run>-<n>`), never real repository names or secrets in any output. Numbers belong in the docs only as dated laptop measurements (see PROGRESS.md).
