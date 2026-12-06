-- What the month's posts dump held: for the manifest and the checks made before the raw file goes.
SELECT
    count(*) AS rows,
    count(*) FILTER (WHERE is_promoted) AS ads,
    count(*) FILTER (WHERE starts_with(subreddit, 'u_')) AS profile_posts,
    count(*) FILTER (WHERE over_18) AS marked_nsfw,
    count(*) FILTER (WHERE id IS NULL OR subreddit IS NULL OR created_utc IS NULL) AS unusable,
    count(*) FILTER (WHERE created_utc < {{month_start}} OR created_utc >= {{month_end}}) AS out_of_month,
    count(*) FILTER (WHERE retrieved_2nd_on IS NOT NULL) AS with_second_collection,
    count(*)::DOUBLE / nullif(max(id) - min(id) + 1, 0) AS id_coverage
FROM read_parquet({{posts_parts}});
