-- What the month's comments dump held: for the manifest and the checks made before the raw file goes.
SELECT
    count(*) AS rows,
    count(*) FILTER (WHERE starts_with(subreddit, 'u_')) AS profile_comments,
    count(*) FILTER (WHERE id IS NULL OR link_id IS NULL OR subreddit IS NULL OR created_utc IS NULL) AS unusable,
    count(*) FILTER (WHERE created_utc < {{month_start}} OR created_utc >= {{month_end}}) AS out_of_month,
    count(*)::DOUBLE / nullif(max(id) - min(id) + 1, 0) AS id_coverage
FROM read_parquet({{comments_parts}});
