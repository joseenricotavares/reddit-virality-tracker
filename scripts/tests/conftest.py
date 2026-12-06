"""A tiny month of dumps, written the way the real ones are."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import zstandard  # noqa: E402
from utils.arctic_shift.landing import Landing  # noqa: E402

MONTH = "2026-09"
MONTH_START = 1788220800


def post(post_id: str, subreddit: str, **fields) -> dict:
    return {
        "id": post_id,
        "subreddit": subreddit,
        "created_utc": MONTH_START + 1000,
        "author": "someone",
        "title": f"title of {post_id}",
        "selftext": "",
        "over_18": False,
        "num_comments": 1,
        "score": 1,
        "_meta": {"retrieved_2nd_on": MONTH_START + 130000},
        **fields,
    }


def comment(comment_id: str, link: str, subreddit: str, **fields) -> dict:
    return {
        "id": comment_id,
        "link_id": f"t3_{link}",
        "parent_id": f"t3_{link}",
        "subreddit": subreddit,
        "created_utc": MONTH_START + 1060,
        "author": "someone",
        "body": "some words",
        "score": 2,
        **fields,
    }


def write_zst(path: Path, records: list[dict], extra_lines: tuple[bytes, ...] = ()) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(record).encode() for record in records] + list(extra_lines)
    path.write_bytes(zstandard.ZstdCompressor().compress(b"\n".join(lines) + b"\n"))
    return path


def month_posts(shift: int = 0) -> list[dict]:
    posts = [
        post("a1", "alive", created_utc=MONTH_START + 2000),
        post("a2", "alive", created_utc=MONTH_START + 1000),
        post("a3", "alive", _meta={"removal_type": "moderator", "retrieved_2nd_on": MONTH_START + 130000}),
        post("n1", "adult", over_18=True),
        post("n2", "adult", over_18=True),
        post("p1", "u_someone"),
        post("ad1", "alive", promoted=True),
    ]
    return [{**record, "created_utc": record["created_utc"] + shift} for record in posts]


def month_comments(shift: int = 0) -> list[dict]:
    robot = [
        comment(f"r{index}", "a1", "alive", author="robot", created_utc=MONTH_START + 2010)
        for index in range(200)
    ]
    comments = [
        comment("c1", "a1", "alive"),
        comment("c2", "n1", "adult"),
        comment("c3", "p1", "u_someone"),
        comment("c4", "zz", "quiet"),
        comment("c5", "a2", "alive", body="[removed]", author="[deleted]"),
        *robot,
    ]
    return [{**record, "created_utc": record["created_utc"] + shift} for record in comments]


def write_month(raw_dir: Path, month: str = MONTH, posts=None, comments=None) -> tuple[Path, Path]:
    return (
        write_zst(
            raw_dir / "reddit" / "submissions" / f"RS_{month}.zst", month_posts() if posts is None else posts
        ),
        write_zst(
            raw_dir / "reddit" / "comments" / f"RC_{month}.zst",
            month_comments() if comments is None else comments,
        ),
    )


@pytest.fixture
def raw_dir(tmp_path: Path) -> Path:
    return tmp_path / "raw"


@pytest.fixture
def landing(tmp_path: Path) -> Landing:
    return Landing(tmp_path / "staging", key=b"a test key", workers=2, memory_gb=1)
