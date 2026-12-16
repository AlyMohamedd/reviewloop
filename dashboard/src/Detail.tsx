import { useApi, type DetailJob } from "./api";
import { Badge, Load, duration, severities, time, type Session } from "./shared";

function Files({ title, names }: { title: string; names: string[] }) {
  return (
    <>
      <h3>{title}</h3>
      <ul className="mono">
        {names.map((name, i) => (
          <li key={i}>
            <bdi>{name}</bdi>
          </li>
        ))}
      </ul>
    </>
  );
}

function Review({ review }: { review: NonNullable<DetailJob["review"]> }) {
  const unknown = [
    review.sample === null && "whether it was of the sample diff",
    review.truncated === null && "whether it was truncated",
  ].filter(Boolean);
  return (
    <>
      <h3>Review</h3>
      <p>
        By <bdi>{review.reviewer}</bdi>
        {review.model !== null && (
          <>
            {" "}
            (<bdi>{review.model}</bdi>)
          </>
        )}
        , {time(review.created_at)}
      </p>
      {review.sample && (
        <p className="notice">
          This is a review of the built-in sample diff, not of the pull request.
        </p>
      )}
      {review.truncated && <p className="notice">The reviewer saw only part of the diff.</p>}
      {!review.posted && (
        <p className="notice">Not posted to GitHub (a dry run, or the post did not happen).</p>
      )}
      {unknown.length > 0 && <p className="quiet">It was not recorded {unknown.join(" or ")}.</p>}
      <p className="text">{review.summary}</p>

      <h3>Findings ({review.finding_counts.total})</h3>
      <p className="quiet">{severities(review.finding_counts)}</p>
      <ul className="findings">
        {review.findings.map((finding, i) => (
          <li key={i}>
            <Badge kind={finding.severity}>{finding.severity}</Badge>
            <bdi className="mono">
              {finding.file}:{finding.line}
            </bdi>
            <p className="text">{finding.comment}</p>
          </li>
        ))}
      </ul>

      {review.failed_files.length > 0 && (
        <Files title={`Failed files (${review.failed_files.length})`} names={review.failed_files} />
      )}
      {(review.dropped_files_count > 0 || review.more_dropped_files) && (
        <>
          <Files
            title={`Dropped files (${review.dropped_files_count})`}
            names={review.dropped_files}
          />
          {review.more_dropped_files && (
            <p className="quiet">The diff was not read to its end, so there may be more.</p>
          )}
        </>
      )}
    </>
  );
}

export function ReviewDetail({ id, token, onUnauthorized }: Session & { id: number }) {
  const loaded = useApi<DetailJob>(`/api/reviews/${id}`, token, onUnauthorized);
  return (
    <Load from={loaded}>
      {(job) => (
        <article>
          <h2>
            Job {job.id}: <bdi>{job.repo ?? "unknown repository"}</bdi>
            {job.pr_number !== null && ` #${job.pr_number}`}
          </h2>
          <dl className="facts">
            <dt>Status</dt>
            <dd>
              <Badge kind={job.status}>{job.status}</Badge>
            </dd>
            <dt>Delivery ID</dt>
            <dd className="mono">{job.delivery_id}</dd>
            <dt>Commit</dt>
            <dd className="mono">{job.head_sha ?? "-"}</dd>
            <dt>Action</dt>
            <dd>{job.action ?? "-"}</dd>
            <dt>Attempts</dt>
            <dd>{job.attempts}</dd>
            <dt>Enqueued</dt>
            <dd>{time(job.enqueued_at)}</dd>
            <dt>Finished</dt>
            <dd>{time(job.finished_at)}</dd>
            <dt>Duration</dt>
            <dd>{duration(job.duration_ms)}</dd>
          </dl>
          {job.error !== null && (
            <>
              <h3>Error</h3>
              <p className="text">{job.error}</p>
            </>
          )}
          {job.review === null ? (
            <p className="quiet">This job has no review.</p>
          ) : (
            <Review review={job.review} />
          )}
        </article>
      )}
    </Load>
  );
}
