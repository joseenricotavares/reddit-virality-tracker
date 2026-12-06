-- A community's whole history from a file export: the same fields, one row per post, in time order.
COPY (
    SELECT
        id, subreddit, created_utc, retrieved_2nd_on, author_hash, title, selftext, is_self, domain,
        post_hint, is_video, is_gallery, has_poll, is_crosspost, over_18, spoiler, stickied,
        distinguished, locked, link_flair_text, is_original_content, subreddit_subscribers,
        num_comments, score, upvote_ratio, removed_by_category, removal_type, was_deleted_later
    FROM read_parquet({{parts}})
    WHERE id IS NOT NULL AND NOT is_promoted
    QUALIFY row_number() OVER (PARTITION BY id ORDER BY retrieved_2nd_on DESC NULLS LAST) = 1
    ORDER BY created_utc
) TO {{target}} (FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 500000);
