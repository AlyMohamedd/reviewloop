-- Records of jobs and reviews (docs/06-plan-m2.md, "What is stored").
-- The diff is never stored.

CREATE TABLE jobs (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    delivery_id text NOT NULL UNIQUE,
    -- NULL where the queued payload did not hold a usable value.
    repo        text,
    pr_number   integer,
    head_sha    text,
    action      text,
    status      text NOT NULL CHECK (status IN ('retrying', 'completed', 'skipped', 'dead')),
    attempts    integer NOT NULL,
    enqueued_at timestamptz,
    started_at  timestamptz,
    finished_at timestamptz,
    duration_ms integer,
    error       text
);

CREATE TABLE reviews (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_id        bigint NOT NULL UNIQUE REFERENCES jobs (id) ON DELETE CASCADE,
    reviewer      text NOT NULL,
    model         text,
    summary       text NOT NULL,
    failed_files  text[] NOT NULL DEFAULT '{}',
    dropped_files text[] NOT NULL DEFAULT '{}',
    posted        boolean NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE findings (
    review_id bigint NOT NULL REFERENCES reviews (id) ON DELETE CASCADE,
    -- The order the reviewer gave them in.
    position  integer NOT NULL,
    file      text NOT NULL,
    line      integer NOT NULL,
    severity  text NOT NULL CHECK (severity IN ('info', 'warning', 'error')),
    comment   text NOT NULL,
    PRIMARY KEY (review_id, position)
);
