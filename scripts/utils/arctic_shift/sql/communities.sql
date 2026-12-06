-- One row per community in the month, NSFW ones included: the activity a community map reads.
-- A community counts as NSFW when at least half of its posts in the month are marked so.
COPY (
    SELECT
        subreddit,
        count(*) AS posts,
        count(*) FILTER (WHERE removed_by_category IS NULL AND removal_type IS NULL) AS clean_posts,
        avg(over_18::INT) AS nsfw_share,
        max(subreddit_subscribers) AS subscribers,
        sum(num_comments) AS comments_reported,
        coalesce(avg(over_18::INT), 0) >= 0.5 AS is_nsfw
    FROM read_parquet({{posts_parts}})
    WHERE subreddit IS NOT NULL
      AND NOT is_promoted
      AND NOT starts_with(subreddit, 'u_')
    GROUP BY subreddit
    ORDER BY subreddit
) TO {{target}} (FORMAT parquet, COMPRESSION zstd);
