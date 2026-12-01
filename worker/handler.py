"""What the worker does with a job.

This is the seam for the review pipeline: M1-07 fetches the diff, M1-08 reviews
it and M1-09 posts or logs the comment. Returning acknowledges the job; raising
leaves it pending, to be retried and finally dead-lettered. The consumer already
adds delivery_id to every log line made while the handler runs. A handler should
finish well within the 60 second reclaim idle time.
"""

import logging

log = logging.getLogger("worker")


def handle_job(job):
    log.info(
        "job received; the review pipeline is not implemented yet",
        extra={"repo": job.repo, "pr_number": job.pr_number, "head_sha": job.head_sha,
               "action": job.action},
    )
