-- The month's posts: no ads, no user profiles, no NSFW communities. Sorted by community and time,
-- which compresses better and lets a reader of one community touch only its row groups.
COPY (
    SELECT
        id, subreddit, created_utc, retrieved_2nd_on, author_hash, title, selftext, is_self, domain,
        post_hint, is_video, is_gallery, has_poll, is_crosspost, over_18, spoiler, stickied,
        distinguished, locked, link_flair_text, is_original_content, subreddit_subscribers,
        num_comments, score, upvote_ratio, removed_by_category, removal_type, was_deleted_later
    FROM read_parquet({{posts_parts}}) AS p
    JOIN read_parquet({{communities}}) AS c USING (subreddit)
    WHERE NOT c.is_nsfw
      AND NOT p.is_promoted
      AND NOT starts_with(p.subreddit, 'u_')
    ORDER BY subreddit, created_utc
) TO {{target}} (FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 500000);
