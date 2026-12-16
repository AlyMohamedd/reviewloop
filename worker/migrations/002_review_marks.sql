-- What a review did not cover (M2-03). NULL in rows written before this file:
-- it is not known.
ALTER TABLE reviews
    -- The built-in sample diff, not the pull request's.
    ADD COLUMN sample boolean,
    -- The reviewer saw only part of the diff.
    ADD COLUMN truncated boolean,
    -- Files left out, which may be more than dropped_files names.
    ADD COLUMN dropped_count integer,
    -- There may be further files left out, not even counted.
    ADD COLUMN more_dropped boolean;
