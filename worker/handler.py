"""What the worker does with a job.

The review pipeline: get the diff, review it, then post or update the pull
request's one comment or, in dry run, log it. Returning acknowledges the job; raising leaves it pending, to be
retried and finally dead-lettered. What was done is returned (records.Result), and
a review that could not be used is put on the exception, so that the consumer can
record either. The consumer already adds delivery_id to every
log line made while the handler runs. A handler should finish well within the 60
second reclaim idle time.
"""

import logging
import time
from dataclasses import replace

import github_auth
from comment_poster import find_comment, is_dry_run, publish_review
from diff_fetcher import API_URL, Diff, fetch_diff
from records import Result
from reviewer import ReviewError, ReviewMetadata
from sample_diff import SAMPLE_DIFF

# Seconds from the start of a job by which the review, including the diff fetch
# and any repair call, must be done. What is left of the 60 second reclaim idle
# time is for posting the comment and acknowledging.
JOB_DEADLINE = 40

log = logging.getLogger("worker")


def get_diff(job, *, base_url=API_URL, credentials=None):
    """The diff to review.

    In dry-run mode with no credentials (the default setup: no GITHUB_APP_ID and
    no GITHUB_TOKEN) GitHub is not called and a built-in sample stands in. With
    credentials, or in a live run (REVIEW_DRY_RUN "false"), the real pull request
    is fetched.
    """
    if credentials is None:
        credentials = github_auth.credentials(job)
    if is_dry_run() and not credentials.available:
        log.warning(
            "using the built-in sample diff, not the pull request's diff: dry run "
            "without GITHUB_APP_ID or GITHUB_TOKEN, so GitHub was not called",
            extra={"repo": job.repo, "pr_number": job.pr_number})
        return Diff(text=SAMPLE_DIFF, truncated=False, files=1, omitted_files=0, sample=True)
    return github_auth.with_refresh(
        credentials,
        lambda token: fetch_diff(job.repo, job.pr_number, token, base_url=base_url))


def handle_job(job, *, reviewer, base_url=API_URL):
    deadline = time.monotonic() + JOB_DEADLINE
    # One per job: in app mode it holds the installation token, so that every
    # call of the job uses the same one and only the first asks GitHub for it.
    credentials = github_auth.credentials(job)
    # First, so that a retry after a lost reply or a lost acknowledgement costs
    # no diff fetch and no Claude call. Nothing in dry run. Raises if GitHub cannot
    # say, as posting then might duplicate.
    earlier = find_comment(job, base_url=base_url, credentials=credentials)
    if earlier is not None and (earlier.same_head or earlier.stale):
        # A stale job would replace the review with one under an older commit;
        # the newer head has a job of its own.
        why = ("already posted: the review comment for this head commit exists"
               if earlier.same_head else
               "stale job: the pull request has a newer head commit and a review comment")
        log.info(
            f"{why}, so the job is acknowledged without a review",
            extra={"repo": job.repo, "pr_number": job.pr_number, "head_sha": job.head_sha,
                   "comment_id": earlier.comment_id})
        return Result(skipped=True)
    diff = get_diff(job, base_url=base_url, credentials=credentials)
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
    # Named in the comment: only the fetcher knows them.
    review = replace(review, omitted=diff.omitted_names, omitted_files=diff.omitted_files,
                     unread=diff.unread)
    # The review may quote the diff, so only its shape is logged here.
    log.info(
        "review ready",
        extra={"repo": job.repo, "pr_number": job.pr_number, "reviewer": review.reviewer,
               "findings": len(review.findings), "truncated": review.truncated,
               "sample": review.sample, "failed_files": len(review.failed)},
    )
    try:
        posted = _publish(job, review, base_url, earlier and earlier.comment_id, credentials)
    except Exception as exc:
        exc.review = review  # for the record of this failed attempt
        raise
    return Result(review=review, posted=posted)


def _publish(job, review, base_url, comment_id, credentials):
    # Some calls to the model failed: try the whole review again while there is
    # an attempt left, and only then settle for part of it. Nothing is kept
    # between attempts. Files left out by the size cap are not failed calls.
    if review.failed and not job.last_attempt:
        reasons = ", ".join(sorted({why for _, why in review.failed}))
        count = len(review.failed)
        raise ReviewError(
            f"partial review on attempt {job.attempt}: {count} "
            f"{'file' if count == 1 else 'files'} not reviewed ({reasons}), so the job is retried")
    # Last, so that the job is acknowledged only once the comment is out.
    return publish_review(job, review, base_url=base_url, comment_id=comment_id,
                          credentials=credentials)
