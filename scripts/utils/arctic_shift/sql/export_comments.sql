-- A community's whole comment history from a file export: one row per comment, by post and time.
COPY (
    SELECT
        subreddit, link_id, id, parent_id, parent_is_post, created_utc, author_hash, body_len,
        body_removed, score, is_submitter, distinguished
    FROM read_parquet({{parts}})
    WHERE id IS NOT NULL
    QUALIFY row_number() OVER (PARTITION BY id ORDER BY created_utc) = 1
    ORDER BY link_id, created_utc
) TO {{target}} (FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 1000000);
