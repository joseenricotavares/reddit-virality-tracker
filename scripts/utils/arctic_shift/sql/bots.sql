-- Authors who behave like robots in the month: at least 200 comments on the month's posts, at least
-- 80% of them within two minutes of the post. They stay in the comments; the label removes them.
COPY (
    SELECT
        c.author_hash,
        count(*) AS comments,
        avg((c.created_utc - p.created_utc <= 120)::INT) AS fast_share
    FROM read_parquet({{comments}}) AS c
    JOIN (SELECT id, created_utc FROM read_parquet({{posts}})) AS p ON c.link_id = p.id
    WHERE c.author_hash IS NOT NULL
    GROUP BY c.author_hash
    HAVING count(*) >= 200 AND avg((c.created_utc - p.created_utc <= 120)::INT) >= 0.8
    ORDER BY comments DESC
) TO {{target}} (FORMAT parquet, COMPRESSION zstd);
