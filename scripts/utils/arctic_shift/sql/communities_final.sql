-- The community table, with the number of comments that were landed for each community.
COPY (
    SELECT c.*, coalesce(n.comments_landed, 0) AS comments_landed
    FROM read_parquet({{communities}}) AS c
    LEFT JOIN (
        SELECT subreddit, count(*) AS comments_landed
        FROM read_parquet({{comments}})
        GROUP BY subreddit
    ) AS n USING (subreddit)
    ORDER BY c.subreddit
) TO {{target}} (FORMAT parquet, COMPRESSION zstd);
