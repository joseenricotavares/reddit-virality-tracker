-- The month's comments: everything outside user profiles and NSFW communities. NSFW is what gets
-- excluded, instead of the month's post list being what is kept, because a comment can arrive in a
-- community that had no new post that month, and it may still count towards an older post's label.
COPY (
    SELECT
        subreddit, link_id, id, parent_id, parent_is_post, created_utc, author_hash, body_len,
        body_removed, score, is_submitter, distinguished
    FROM read_parquet({{comments_parts}})
    WHERE subreddit IS NOT NULL
      AND NOT starts_with(subreddit, 'u_')
      AND subreddit NOT IN (SELECT subreddit FROM read_parquet({{communities}}) WHERE is_nsfw)
    ORDER BY subreddit, link_id, created_utc
) TO {{target}} (FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 1000000);
