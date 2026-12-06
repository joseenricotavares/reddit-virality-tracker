"""A whole month: what lands, what does not, and that no interruption can leave a wrong result."""

from __future__ import annotations

import json
import os
from pathlib import Path

import duckdb
import pytest
from conftest import MONTH, MONTH_START, comment, month_posts, post, write_month, write_zst
from utils.arctic_shift import landing as landing_module
from utils.arctic_shift.landing import Landing


def _rows(path: Path, sql: str) -> list[tuple]:
    return duckdb.sql(sql.format(path=f"read_parquet('{path.as_posix()}')")).fetchall()


def _land(landing: Landing, raw_dir: Path) -> dict:
    return landing.land_month(MONTH, *write_month(raw_dir), "abc123")


def test_the_month_lands_without_ads_profiles_or_nsfw_communities(landing, raw_dir):
    _land(landing, raw_dir)
    posts = landing.table_path("posts", MONTH)
    assert _rows(posts, "SELECT DISTINCT subreddit FROM {path}") == [("alive",)]
    assert _rows(posts, "SELECT count(*) FROM {path}") == [(3,)]


def test_posts_stay_sorted_and_removed_ones_stay_marked(landing, raw_dir):
    _land(landing, raw_dir)
    posts = landing.table_path("posts", MONTH)
    times = [row[0] for row in _rows(posts, "SELECT created_utc FROM {path}")]
    assert times == sorted(times)
    assert _rows(posts, "SELECT count(*) FROM {path} WHERE removal_type = 'moderator'") == [(1,)]


def test_the_ad_flag_does_not_reach_the_landed_table(landing, raw_dir):
    _land(landing, raw_dir)
    columns = [row[0] for row in _rows(landing.table_path("posts", MONTH), "DESCRIBE SELECT * FROM {path}")]
    assert "is_promoted" not in columns
    # The 28 kept fields, plus the month a reader gets from the folder name.
    assert len(columns) == 29


def test_a_comment_in_a_community_without_posts_this_month_stays(landing, raw_dir):
    _land(landing, raw_dir)
    found = dict(
        _rows(landing.table_path("comments", MONTH), "SELECT subreddit, count(*) FROM {path} GROUP BY 1")
    )
    assert found == {"alive": 202, "quiet": 1}


def test_the_community_table_describes_nsfw_ones_too(landing, raw_dir):
    _land(landing, raw_dir)
    rows = _rows(
        landing.table_path("communities", MONTH),
        "SELECT subreddit, posts, clean_posts, is_nsfw, comments_landed FROM {path}",
    )
    assert {row[0]: row[1:] for row in rows} == {"alive": (3, 2, False, 202), "adult": (2, 2, True, 0)}


def test_the_robot_table_finds_the_fast_prolific_author_only(landing, raw_dir):
    _land(landing, raw_dir)
    assert _rows(landing.table_path("bots", MONTH), "SELECT comments FROM {path}") == [(200,)]


def test_the_manifest_records_what_a_reader_needs_after_the_raw_is_gone(landing, raw_dir):
    _land(landing, raw_dir)
    manifest = json.loads(landing.manifest_path(MONTH).read_text(encoding="utf-8"))
    assert manifest["source"]["infohash"] == "abc123"
    assert manifest["counts"]["posts_dump"]["rows"] == 7
    assert manifest["counts"]["posts_dump"]["ads"] == 1
    assert manifest["counts"]["communities_kept"] == 1
    assert manifest["tables"]["posts"]["rows"] == 3
    assert len(manifest["fields"]["posts"]) == 28
    assert not landing.work_dir(MONTH).exists()


def test_a_crash_in_the_middle_loses_nothing_and_changes_nothing(landing, raw_dir, monkeypatch):
    files = write_month(raw_dir)
    real_sql = landing_module._sql

    def fail_at_the_comments(name, **params):
        if name == "comments":
            raise RuntimeError("power cut")
        return real_sql(name, **params)

    monkeypatch.setattr(landing_module, "_sql", fail_at_the_comments)
    with pytest.raises(RuntimeError):
        landing.land_month(MONTH, *files, "abc123")
    assert not landing.is_landed(MONTH)
    assert not landing.table_path("posts", MONTH).exists()
    sorted_posts = landing.work_dir(MONTH) / "posts.parquet"
    posts_time = sorted_posts.stat().st_mtime_ns

    calls = []

    def count_calls(name, **params):
        calls.append(name)
        return real_sql(name, **params)

    monkeypatch.setattr(landing_module, "_sql", count_calls)
    manifest = landing.land_month(MONTH, *files, "abc123")
    assert "posts" not in calls and "comments" in calls
    assert landing.table_path("posts", MONTH).stat().st_mtime_ns == posts_time
    assert manifest["tables"]["comments"]["rows"] == 203


def test_a_crash_just_before_the_commit_finishes_without_the_raw(landing, raw_dir, monkeypatch):
    files = write_month(raw_dir)
    real_replace = os.replace
    commit = str(landing.manifest_path(MONTH))

    def fail_on_the_commit(source, destination):
        if str(destination) == commit:
            raise RuntimeError("power cut")
        real_replace(source, destination)

    monkeypatch.setattr(landing_module.os, "replace", fail_on_the_commit)
    with pytest.raises(RuntimeError):
        landing.land_month(MONTH, *files, "abc123")
    assert not landing.is_landed(MONTH)

    monkeypatch.setattr(landing_module.os, "replace", real_replace)
    for path in files:
        path.unlink()
    manifest = landing.land_month(MONTH, *files, "abc123")
    assert landing.is_landed(MONTH)
    assert manifest["tables"]["comments"]["rows"] == 203


def test_a_dump_full_of_broken_lines_stops_before_anything_is_published(landing, raw_dir):
    files = write_month(raw_dir)
    write_zst(files[0], month_posts(), extra_lines=(b"not json",) * 5)
    with pytest.raises(ValueError):
        landing.land_month(MONTH, *files, "abc123")
    assert not landing.is_landed(MONTH)
    assert not landing.table_path("posts", MONTH).exists()
    assert files[0].exists()


def test_a_dump_from_another_month_is_refused(landing, raw_dir):
    elsewhere = [post(f"x{index}", "alive", created_utc=MONTH_START - 86400) for index in range(10)]
    with pytest.raises(ValueError):
        landing.land_month(MONTH, *write_month(raw_dir, posts=elsewhere), "abc123")


def test_a_different_author_key_stops_the_run(landing, raw_dir):
    _land(landing, raw_dir)
    landing.check_author_key()
    with pytest.raises(SystemExit):
        Landing(landing.staging, key=b"another key").check_author_key()


def test_an_export_lands_apart_and_without_duplicates(landing, tmp_path):
    posts_file, comments_file = tmp_path / "posts.jsonl", tmp_path / "comments.jsonl"
    posts = [post("a", "startups"), post("a", "startups"), post("b", "startups", created_utc=1201238663)]
    comments = [comment("c", "a", "startups"), comment("c", "a", "startups")]
    posts_file.write_text("\n".join(json.dumps(p) for p in posts) + "\n", encoding="utf-8")
    comments_file.write_text("\n".join(json.dumps(c) for c in comments) + "\n", encoding="utf-8")

    landing.land_export("r_startups", posts_file, comments_file)

    assert landing.is_landed("export-r_startups")
    assert _rows(landing.export_path("r_startups", "posts"), "SELECT count(*) FROM {path}") == [(2,)]
    assert _rows(landing.export_path("r_startups", "comments"), "SELECT count(*) FROM {path}") == [(1,)]
    assert posts_file.exists()
