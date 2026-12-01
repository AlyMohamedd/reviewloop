"""A worker process for the crash tests: worker_process.py MODE REDIS_URL NAME.

Modes: "hang" never finishes a job, "crash" exits the whole process in the
middle of it, "complete" finishes it. Every start and completion is recorded in
Redis, with the process ID and the delivery count.
"""

import json
import logging
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from consumer import GROUP, JOB_STREAM, Consumer, Stop, connect  # noqa: E402
from logs import setup_logging  # noqa: E402

STARTED_KEY = "test:started"
COMPLETED_KEY = "test:completed"


def main(mode, url, name):
    setup_logging()
    client = connect(url)
    # The tests wait for this line before they time anything else.
    logging.getLogger("worker").info("worker started", extra={"consumer": name})

    def record(key, job):
        [entry] = client.xpending_range(JOB_STREAM, GROUP, min="-", max="+", count=1)
        client.rpush(key, json.dumps({
            "worker": name,
            "pid": os.getpid(),
            "delivery_id": job.delivery_id,
            "deliveries": entry["times_delivered"],
        }))

    def handler(job):
        record(STARTED_KEY, job)
        if mode == "crash":
            os._exit(70)
        if mode == "hang":
            time.sleep(300)
        record(COMPLETED_KEY, job)

    Consumer(client, handler, name, claim_idle_ms=200, block_ms=50).run(Stop())


if __name__ == "__main__":
    main(*sys.argv[1:4])
