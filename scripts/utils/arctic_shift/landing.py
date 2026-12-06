"""A month of Arctic Shift dumps into its four tables, in steps that each survive an interruption.

There is no progress file: what exists on disk says how far a month got. Every step writes to a
temporary name and renames at the end, so a file with its final name is always whole. Everything
happens in a work folder, and the month only counts as landed when its manifest appears, which is the
last rename of all.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pyarrow.parquet as pq

from utils.arctic_shift.dumps import COMMENT_SCHEMA, POST_SCHEMA, key_fingerprint, run_pass

log = logging.getLogger(__name__)

LANDING_VERSION = "0.1.0"
MONTH_TABLES = ("posts", "comments", "communities", "bots")
FILTER_RULE = (
    "no ads, no user profiles, no community with at least half of the month's posts marked NSFW; "
    "removed and deleted posts stay, marked"
)
_SQL_DIR = Path(__file__).parent / "sql"


def _sql(name: str, **params: Path | int) -> str:
    """The text of sql/<name>.sql with its placeholders filled; only paths and integers go in."""
    text = (_SQL_DIR / f"{name}.sql").read_text(encoding="utf-8")
    for key, value in params.items():
        literal = (
            "'" + value.as_posix().replace("'", "''") + "'" if isinstance(value, Path) else str(int(value))
        )
        text = text.replace("{{" + key + "}}", literal)
    return text


def _connect(spill: Path, memory_gb: int, threads: int) -> duckdb.DuckDBPyConnection:
    spill.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    con.execute(f"SET memory_limit = '{int(memory_gb)}GB'")
    con.execute(f"SET threads = {int(threads)}")
    con.execute("SET temp_directory = '" + spill.as_posix().replace("'", "''") + "'")
    con.execute("SET preserve_insertion_order = false")
    return con


def _row(con: duckdb.DuckDBPyConnection, sql: str) -> dict[str, Any]:
    cursor = con.execute(sql)
    names = [column[0] for column in cursor.description]
    return dict(zip(names, cursor.fetchone(), strict=True))


def _once(target: Path, produce: Callable[[Path], None]) -> None:
    if target.exists():
        return
    temporary = target.with_name(f"{target.name}.tmp")
    temporary.unlink(missing_ok=True)
    produce(temporary)
    os.replace(temporary, target)


def _write_json(path: Path, content: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.tmp")
    temporary.write_text(json.dumps(content, indent=1), encoding="utf-8")
    os.replace(temporary, path)


def _describe_table(path: Path) -> dict[str, Any]:
    with path.open("rb") as handle:
        digest = hashlib.file_digest(handle, "blake2b").hexdigest()
    return {"rows": pq.read_metadata(path).num_rows, "bytes": path.stat().st_size, "blake2b": digest}


def _month_bounds(month: str) -> tuple[int, int]:
    year, number = int(month[:4]), int(month[5:7])
    following = (year + 1, 1) if number == 12 else (year, number + 1)
    start = datetime(year, number, 1, tzinfo=UTC)
    end = datetime(following[0], following[1], 1, tzinfo=UTC)
    return int(start.timestamp()), int(end.timestamp())


def _check_dump(name: str, stats: dict[str, int], counts: dict[str, Any]) -> None:
    """A silent change in a dump's shape must fail here, loudly, while the raw file still exists."""
    rows = stats["rows"]
    if (
        rows == 0
        or stats["bad_lines"] > 0.001 * rows
        or counts["unusable"] > 0.001 * rows
        or counts["out_of_month"] > 0.01 * rows
    ):
        raise ValueError(f"{name} does not look like a month's dump: {stats} {counts}")


class Landing:
    """Where the tables go, the key that hashes the authors, and how much of the machine to take."""

    def __init__(self, staging: Path, key: bytes, workers: int = 8, memory_gb: int = 10) -> None:
        self.staging = staging
        self.key = key
        self.workers = workers
        self.memory_gb = memory_gb

    def manifest_path(self, name: str) -> Path:
        return self.staging / "manifests" / f"{name}.json"

    def table_path(self, kind: str, month: str) -> Path:
        return self.staging / kind / f"month={month}" / "data.parquet"

    def export_path(self, source: str, kind: str) -> Path:
        return self.staging / "exports" / source / f"{kind}.parquet"

    def work_dir(self, name: str) -> Path:
        return self.staging / ".work" / name

    def is_landed(self, name: str) -> bool:
        return self.manifest_path(name).exists()

    def check_author_key(self) -> None:
        """Authors only match across months under one key, so a different key must stop the run."""
        fingerprint = key_fingerprint(self.key)
        for manifest in sorted((self.staging / "manifests").glob("*.json")):
            if json.loads(manifest.read_text(encoding="utf-8"))["author_key_fingerprint"] != fingerprint:
                raise SystemExit(f"{manifest.name} was hashed with another author key; restore that key")

    def land_month(self, month: str, posts_file: Path, comments_file: Path, infohash: str) -> dict[str, Any]:
        """Turn a month's two dumps into its four tables; the manifest appearing is the commit."""
        started = time.monotonic()
        work = self.work_dir(month)
        work.mkdir(parents=True, exist_ok=True)
        pending_manifest = work / "manifest.json"
        if pending_manifest.exists():
            manifest = json.loads(pending_manifest.read_text(encoding="utf-8"))
        else:
            manifest = self._build_month(month, posts_file, comments_file, infohash, work)
            _write_json(pending_manifest, manifest)

        for kind in MONTH_TABLES:
            source, target = work / f"{kind}.parquet", self.table_path(kind, month)
            if source.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(source, target)
        self.manifest_path(month).parent.mkdir(parents=True, exist_ok=True)
        os.replace(pending_manifest, self.manifest_path(month))
        shutil.rmtree(work, ignore_errors=True)

        tables = manifest["tables"]
        log.info(
            "%s landed: %d posts, %d comments, %.1f GB, in %.0f min",
            month,
            tables["posts"]["rows"],
            tables["comments"]["rows"],
            sum(table["bytes"] for table in tables.values()) / 1e9,
            (time.monotonic() - started) / 60,
        )
        return manifest

    def _build_month(
        self, month: str, posts_file: Path, comments_file: Path, infohash: str, work: Path
    ) -> dict[str, Any]:
        posts_dir, comments_dir = work / "posts_parts", work / "comments_parts"
        posts_stats = run_pass("posts", posts_file, posts_dir, self.key, self.workers)
        comments_stats = run_pass("comments", comments_file, comments_dir, self.key, self.workers)

        posts_parts, comments_parts = posts_dir / "part-*.parquet", comments_dir / "part-*.parquet"
        activity, posts = work / "activity.parquet", work / "posts.parquet"
        comments, bots = work / "comments.parquet", work / "bots.parquet"
        communities = work / "communities.parquet"
        start, end = _month_bounds(month)

        con = _connect(work / "spill", self.memory_gb, self.workers)
        try:
            posts_counts = _row(
                con, _sql("posts_counts", posts_parts=posts_parts, month_start=start, month_end=end)
            )
            comments_counts = _row(
                con, _sql("comments_counts", comments_parts=comments_parts, month_start=start, month_end=end)
            )
            _check_dump(posts_file.name, posts_stats, posts_counts)
            _check_dump(comments_file.name, comments_stats, comments_counts)
            if posts_counts["with_second_collection"] < 0.5 * posts_stats["rows"]:
                log.warning(
                    "%s: only %d of %d posts have the second collection",
                    month,
                    posts_counts["with_second_collection"],
                    posts_stats["rows"],
                )

            _once(activity, lambda t: con.execute(_sql("communities", posts_parts=posts_parts, target=t)))
            log.info("%s: community table done; sorting the posts", month)
            _once(
                posts,
                lambda t: con.execute(_sql("posts", posts_parts=posts_parts, communities=activity, target=t)),
            )
            log.info("%s: posts sorted; sorting the comments", month)
            _once(
                comments,
                lambda t: con.execute(
                    _sql("comments", comments_parts=comments_parts, communities=activity, target=t)
                ),
            )
            log.info("%s: comments sorted; finding the robots", month)
            _once(bots, lambda t: con.execute(_sql("bots", comments=comments, posts=posts, target=t)))
            _once(
                communities,
                lambda t: con.execute(
                    _sql("communities_final", communities=activity, comments=comments, target=t)
                ),
            )
            seen, kept, kept_posts = con.execute(
                "SELECT count(*), count(*) FILTER (NOT is_nsfw), "
                "coalesce(sum(posts) FILTER (NOT is_nsfw), 0) FROM read_parquet(?)",
                [communities.as_posix()],
            ).fetchone()
        finally:
            con.close()

        tables = {kind: _describe_table(work / f"{kind}.parquet") for kind in MONTH_TABLES}
        if tables["posts"]["rows"] != kept_posts:
            raise ValueError(
                f"{month}: {tables['posts']['rows']} posts landed, the communities say {kept_posts}"
            )
        if not 0 < tables["comments"]["rows"] <= comments_stats["rows"]:
            raise ValueError(f"{month}: the landed comments do not fit the dump")

        return {
            "name": month,
            "landing_version": LANDING_VERSION,
            "landed_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "author_key_fingerprint": key_fingerprint(self.key),
            "source": {
                "kind": "arctic_shift_torrent",
                "infohash": infohash,
                "files": [{"name": p.name, "bytes": p.stat().st_size} for p in (posts_file, comments_file)],
            },
            "filter": FILTER_RULE,
            "fields": {
                "posts": [name for name in POST_SCHEMA.names if name != "is_promoted"],
                "comments": list(COMMENT_SCHEMA.names),
            },
            "counts": {
                "posts_dump": {**posts_counts, **posts_stats},
                "comments_dump": {**comments_counts, **comments_stats},
                "communities_seen": seen,
                "communities_kept": kept,
            },
            "tables": tables,
        }

    def land_export(self, source: str, posts_file: Path, comments_file: Path) -> None:
        """A community's history from file exports: the same fields, kept apart from the monthly dumps."""
        name = f"export-{source}"
        work = self.work_dir(name)
        work.mkdir(parents=True, exist_ok=True)
        run_pass("posts", posts_file, work / "posts_parts", self.key, self.workers)
        run_pass("comments", comments_file, work / "comments_parts", self.key, self.workers)

        con = _connect(work / "spill", self.memory_gb, self.workers)
        try:
            for kind in ("posts", "comments"):
                parts = work / f"{kind}_parts" / "part-*.parquet"
                _once(
                    work / f"{kind}.parquet",
                    lambda t, kind=kind, parts=parts: con.execute(
                        _sql(f"export_{kind}", parts=parts, target=t)
                    ),
                )
        finally:
            con.close()

        manifest = {
            "name": name,
            "landing_version": LANDING_VERSION,
            "landed_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "author_key_fingerprint": key_fingerprint(self.key),
            "source": {
                "kind": "file_export",
                "files": [{"name": p.name, "bytes": p.stat().st_size} for p in (posts_file, comments_file)],
            },
            "tables": {kind: _describe_table(work / f"{kind}.parquet") for kind in ("posts", "comments")},
        }
        for kind in ("posts", "comments"):
            target = self.export_path(source, kind)
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(work / f"{kind}.parquet", target)
        _write_json(self.manifest_path(name), manifest)
        shutil.rmtree(work, ignore_errors=True)
        log.info(
            "%s landed: %d posts, %d comments",
            name,
            manifest["tables"]["posts"]["rows"],
            manifest["tables"]["comments"]["rows"],
        )
