"""Which fields survive, how an author is hidden, and a pass that resumes where it stopped."""

from __future__ import annotations

from pathlib import Path

from conftest import comment, post, write_zst
from utils.arctic_shift import dumps
from utils.arctic_shift.dumps import (
    COMMENT_SCHEMA,
    POST_SCHEMA,
    comment_row,
    iter_blocks,
    load_author_key,
    post_row,
    rows_to_table,
    run_pass,
)

KEY = b"a test key"


def _post(record: dict, key: bytes = KEY) -> dict:
    return dict(zip(POST_SCHEMA.names, post_row(record, key), strict=True))


def _comment(record: dict) -> dict:
    return dict(zip(COMMENT_SCHEMA.names, comment_row(record, KEY), strict=True))


def test_a_post_keeps_the_second_collection_and_never_the_author_name():
    row = _post(post("zz", "alive", author="alice"))
    assert row["id"] == int("zz", 36)
    assert row["retrieved_2nd_on"] is not None
    assert "alice" not in row.values()
    assert isinstance(row["author_hash"], int)


def test_an_author_hash_depends_on_the_key_and_is_stable_within_it():
    first = _post(post("a", "s", author="alice"))["author_hash"]
    again = _post(post("b", "t", author="alice"))["author_hash"]
    other = _post(post("a", "s", author="alice"), b"another")["author_hash"]
    assert first == again != other


def test_a_deleted_author_has_no_hash():
    assert _post(post("a", "s", author="[deleted]"))["author_hash"] is None


def test_an_ad_is_recognized_by_either_mark():
    assert _post(post("a", "s", promoted=True))["is_promoted"]
    assert _post(post("a", "s", ad_business={}))["is_promoted"]
    assert not _post(post("a", "s"))["is_promoted"]


def test_a_comment_keeps_the_length_of_its_body_and_not_the_body():
    row = _comment(comment("c", "p", "s", body="four"))
    assert row["body_len"] == 4
    assert not row["body_removed"]
    assert "four" not in row.values()
    assert _comment(comment("c", "p", "s", body="[removed]"))["body_removed"]


def test_a_wrong_type_in_a_field_becomes_null_instead_of_failing_the_block():
    good = post_row(post("a", "s"), KEY)
    bad = post_row(post("b", "s", score="many", title=7, upvote_ratio="x"), KEY)
    table = rows_to_table(POST_SCHEMA, [good, bad])
    assert table["score"][1].as_py() is None
    assert table["title"][1].as_py() is None


def test_a_key_file_is_created_once_and_the_environment_wins(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("VIRAL_REDDIT_AUTHOR_KEY", raising=False)
    path = tmp_path / "secret" / "key"
    first = load_author_key(path)
    assert load_author_key(path) == first
    monkeypatch.setenv("VIRAL_REDDIT_AUTHOR_KEY", "from the environment")
    assert load_author_key(path) == b"from the environment"


def test_blocks_only_cut_at_line_ends(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(dumps, "BLOCK_BYTES", 500)
    path = write_zst(tmp_path / "RS.zst", [post(f"p{i}", "alive") for i in range(50)])
    blocks = list(iter_blocks(path))
    assert len(blocks) > 1
    assert all(block.endswith(b"\n") for block in blocks)
    assert sum(block.count(b"\n") for block in blocks) == 50


def test_a_pass_counts_every_row_and_every_bad_line(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(dumps, "BLOCK_BYTES", 2000)
    records = [post(f"p{i}", "alive") for i in range(40)]
    source = write_zst(tmp_path / "RS.zst", records, extra_lines=(b"not json", b"{broken"))
    stats = run_pass("posts", source, tmp_path / "parts", KEY, workers=2)
    assert stats["rows"] == 40
    assert stats["bad_lines"] == 2


def test_an_interrupted_pass_redoes_only_the_missing_parts(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(dumps, "BLOCK_BYTES", 2000)
    source = write_zst(tmp_path / "RS.zst", [post(f"p{i}", "alive") for i in range(40)])
    parts = tmp_path / "parts"
    full = run_pass("posts", source, parts, KEY, workers=2)
    assert full["parts"] > 2

    (parts / "_complete.json").unlink()
    (parts / "part-00001.parquet").unlink()
    kept = parts / "part-00000.parquet"
    kept_time = kept.stat().st_mtime_ns

    assert run_pass("posts", source, parts, KEY, workers=2) == full
    assert (parts / "part-00001.parquet").exists()
    assert kept.stat().st_mtime_ns == kept_time


def test_a_finished_pass_does_not_read_the_dump_again(tmp_path: Path):
    source = write_zst(tmp_path / "RS.zst", [post("a", "alive")])
    first = run_pass("posts", source, tmp_path / "parts", KEY, workers=1)
    source.unlink()
    assert run_pass("posts", source, tmp_path / "parts", KEY, workers=1) == first
