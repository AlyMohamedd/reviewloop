"""What the worker does with a job.

This is the seam for the review pipeline: get the diff, review it (both here) and
post or log the comment (M1-09). Returning acknowledges the job; raising leaves
it pending, to be retried and finally dead-lettered. The consumer already adds
delivery_id to every log line made while the handler runs. A handler should
finish well within the 60 second reclaim idle time.
"""

import logging
import os
import time

from diff_fetcher import API_URL, Diff, fetch_diff
from reviewer import ReviewMetadata
from sample_diff import SAMPLE_DIFF

# Seconds from the start of a job by which the review, including the diff fetch
# and any repair call, must be done. What is left of the 60 second reclaim idle
# time is for posting the comment and acknowledging.
JOB_DEADLINE = 45

log = logging.getLogger("worker")


def get_diff(job, *, base_url=API_URL):
    """The diff to review.

    In dry-run mode with no GITHUB_TOKEN (the default setup) GitHub is not
    called and a built-in sample stands in. With a token, or with any
    REVIEW_DRY_RUN value other than "true" or empty, the real pull request is
    fetched.
    """
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    dry_run = os.environ.get("REVIEW_DRY_RUN", "").strip().lower() in ("", "true")
    if dry_run and not token:
        log.warning(
            "using the built-in sample diff, not the pull request's diff: dry run "
            "without GITHUB_TOKEN, so GitHub was not called",
            extra={"repo": job.repo, "pr_number": job.pr_number})
        return Diff(text=SAMPLE_DIFF, truncated=False, files=1, omitted_files=0, sample=True)
    return fetch_diff(job.repo, job.pr_number, token, base_url=base_url)


def handle_job(job, *, reviewer, base_url=API_URL):
    deadline = time.monotonic() + JOB_DEADLINE
    diff = get_diff(job, base_url=base_url)
    # Sizes only: the diff is the repository's source code.
    log.info(
        "diff ready",
        extra={"repo": job.repo, "pr_number": job.pr_number, "head_sha": job.head_sha,
               "action": job.action, "diff_bytes": len(diff.text.encode()), "files": diff.files,
               "omitted_files": diff.omitted_files, "truncated": diff.truncated,
               "sample": diff.sample},
    )
    review = reviewer.review(diff.text, ReviewMetadata(
        repo=job.repo, pr_number=job.pr_number, head_sha=job.head_sha,
        truncated=diff.truncated, sample=diff.sample, deadline=deadline))
    # The review may quote the diff, so only its shape is logged here.
    log.info(
        "review ready; posting is not implemented yet",
        extra={"repo": job.repo, "pr_number": job.pr_number, "reviewer": review.reviewer,
               "findings": len(review.findings), "truncated": review.truncated,
               "sample": review.sample},
    )
