import { useApi, type ListJob, type Page, type Stats } from "./api";
import { Badge, Load, duration, severities, time, type Session } from "./shared";

export const PAGE_SIZE = 20;

export function Statistics({ token, onUnauthorized }: Session) {
  const stats = useApi<Stats>("/api/stats", token, onUnauthorized);
  return (
    <section aria-label="Statistics">
      <Load from={stats}>
        {({ jobs, reviews, findings, average_duration_ms }) => (
          <dl className="tiles">
            <div>
              <dt>Jobs</dt>
              <dd>{jobs.total}</dd>
              <dd className="quiet">
                {jobs.by_status.completed} completed, {jobs.by_status.retrying} retrying,{" "}
                {jobs.by_status.skipped} skipped, {jobs.by_status.dead} dead
              </dd>
            </div>
            <div>
              <dt>Reviews</dt>
              <dd>{reviews.total}</dd>
              <dd className="quiet">
                {reviews.posted} posted, {reviews.sample} sample, {reviews.truncated} truncated
              </dd>
            </div>
            <div>
              <dt>Findings</dt>
              <dd>{findings.total}</dd>
              <dd className="quiet">{severities(findings)}</dd>
            </div>
            <div>
              <dt>Average duration</dt>
              <dd>{duration(average_duration_ms)}</dd>
              <dd className="quiet">completed jobs</dd>
            </div>
          </dl>
        )}
      </Load>
    </section>
  );
}

function Row({ job, onOpen }: { job: ListJob; onOpen: (id: number) => void }) {
  const review = job.review;
  return (
    <tr>
      <td>
        <button aria-label={`Open review ${job.id}`} onClick={() => onOpen(job.id)}>
          {job.id}
        </button>
      </td>
      <td>
        <bdi>{job.repo ?? "unknown repository"}</bdi>
        {job.pr_number !== null && ` #${job.pr_number}`}
        <div className="quiet mono">{job.delivery_id}</div>
      </td>
      <td>
        <Badge kind={job.status}>{job.status}</Badge>
      </td>
      <td>
        {review === null ? (
          <span className="quiet">no review</span>
        ) : (
          <>
            <bdi>{review.reviewer}</bdi>
            {review.sample && <Badge kind="mark">sample diff</Badge>}
            {review.truncated && <Badge kind="mark">truncated</Badge>}
            {!review.posted && <Badge kind="mark">not posted</Badge>}
          </>
        )}
      </td>
      <td>
        {review === null ? (
          "-"
        ) : (
          <>
            {severities(review.findings)}
            {(review.failed_files_count > 0 || review.dropped_files_count > 0) && (
              <div className="quiet">
                Files: {review.failed_files_count} failed, {review.dropped_files_count} dropped
              </div>
            )}
          </>
        )}
      </td>
      <td>{time(job.finished_at ?? job.started_at)}</td>
    </tr>
  );
}

interface ListProps extends Session {
  /** The `before` of each page opened, newest page first; empty is the newest. */
  pages: number[];
  onPages: (pages: number[]) => void;
  onOpen: (id: number) => void;
}

export function ReviewList({ token, onUnauthorized, pages, onPages, onOpen }: ListProps) {
  const before = pages.at(-1);
  const query = `limit=${PAGE_SIZE}${before === undefined ? "" : `&before=${before}`}`;
  const page = useApi<Page>(`/api/reviews?${query}`, token, onUnauthorized);
  const next = page.data?.next_before ?? null;
  return (
    <section aria-label="Reviews">
      <h2>Reviews</h2>
      <Load from={page}>
        {({ items }) =>
          items.length === 0 ? (
            <p className="quiet">No jobs recorded yet.</p>
          ) : (
            <div className="scroll">
              <table>
                <thead>
                  <tr>
                    <th>Job</th>
                    <th>Pull request</th>
                    <th>Status</th>
                    <th>Review</th>
                    <th>Findings</th>
                    <th>Finished</th>
                  </tr>
                </thead>
                <tbody>
                  {items.map((job) => (
                    <Row key={job.id} job={job} onOpen={onOpen} />
                  ))}
                </tbody>
              </table>
            </div>
          )
        }
      </Load>
      <p>
        <button disabled={pages.length === 0} onClick={() => onPages(pages.slice(0, -1))}>
          Newer
        </button>{" "}
        <button disabled={next === null} onClick={() => next !== null && onPages([...pages, next])}>
          Older
        </button>
      </p>
    </section>
  );
}
