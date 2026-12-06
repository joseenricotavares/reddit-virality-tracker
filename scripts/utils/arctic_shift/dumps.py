"""An Arctic Shift dump into Parquet parts: which fields stay, and a resumable pass over the file.

The comment body becomes its length, and the author a keyed hash: a name is never stored, while the
same person still matches across months as long as the key does not change.

The main process cuts the decompressed text into blocks at line ends and hands them to a few worker
processes, never holding more than a handful at once. The cut only depends on the file, so block N is
the same on every run: a part already on disk is skipped, and an interrupted pass loses at most the
blocks that were in flight.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import signal
import time
from collections.abc import Iterator
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, wait
from pathlib import Path
from typing import Any

import orjson
import pyarrow as pa
import pyarrow.parquet as pq
import zstandard

log = logging.getLogger(__name__)

BLOCK_BYTES = 128 * 1024 * 1024  # changing it invalidates the parts of a month left unfinished
_COMPLETE = "_complete.json"

# Both names keep the project's first name on purpose. Every landed month was hashed under the key
# they point to; renamed, they would point to no key, the next run would create a new one, and its
# fingerprint would no longer match the manifests.
KEY_ENV = "VIRAL_REDDIT_AUTHOR_KEY"
KEY_FILE = Path.home() / ".viral_reddit" / "author_hash.key"

POST_SCHEMA = pa.schema(
    [
        ("id", pa.int64()),
        ("subreddit", pa.string()),
        ("created_utc", pa.int64()),
        ("retrieved_2nd_on", pa.int64()),
        ("author_hash", pa.int64()),
        ("title", pa.string()),
        ("selftext", pa.string()),
        ("is_self", pa.bool_()),
        ("domain", pa.string()),
        ("post_hint", pa.string()),
        ("is_video", pa.bool_()),
        ("is_gallery", pa.bool_()),
        ("has_poll", pa.bool_()),
        ("is_crosspost", pa.bool_()),
        ("over_18", pa.bool_()),
        ("spoiler", pa.bool_()),
        ("stickied", pa.bool_()),
        ("distinguished", pa.string()),
        ("locked", pa.bool_()),
        ("link_flair_text", pa.string()),
        ("is_original_content", pa.bool_()),
        ("subreddit_subscribers", pa.int64()),
        ("num_comments", pa.int32()),
        ("score", pa.int32()),
        ("upvote_ratio", pa.float32()),
        ("removed_by_category", pa.string()),
        ("removal_type", pa.string()),
        ("was_deleted_later", pa.bool_()),
        # Only read to drop the ads in the next step; it is not a landed field.
        ("is_promoted", pa.bool_()),
    ]
)

COMMENT_SCHEMA = pa.schema(
    [
        ("subreddit", pa.string()),
        ("link_id", pa.int64()),
        ("id", pa.int64()),
        ("parent_id", pa.int64()),
        ("parent_is_post", pa.bool_()),
        ("created_utc", pa.int64()),
        ("author_hash", pa.int64()),
        ("body_len", pa.int32()),
        ("body_removed", pa.bool_()),
        ("score", pa.int32()),
        ("is_submitter", pa.bool_()),
        ("distinguished", pa.string()),
    ]
)


def load_author_key(key_file: Path = KEY_FILE) -> bytes:
    """The environment wins; otherwise a key file outside the repository, created on the first run."""
    if value := os.environ.get(KEY_ENV):
        return value.encode()
    if not key_file.exists():
        key_file.parent.mkdir(parents=True, exist_ok=True)
        key_file.write_text(secrets.token_hex(32), encoding="ascii")
        log.info("created the author key at %s: back it up, the landed months depend on it", key_file)
    return key_file.read_text(encoding="ascii").strip().encode()


def key_fingerprint(key: bytes) -> str:
    """Written in every manifest: two months hashed with different keys must not pass unnoticed."""
    return hashlib.blake2b(key, digest_size=8, person=b"fingerprint").hexdigest()


def _base36(value: Any) -> int | None:
    if not value or not isinstance(value, str):
        return None
    if value[2:3] == "_":  # the t1_ and t3_ prefixes
        value = value[3:]
    try:
        return int(value, 36)
    except ValueError:
        return None


def _author_hash(name: Any, key: bytes) -> int | None:
    if not name or not isinstance(name, str) or name in ("[deleted]", "[removed]"):
        return None
    digest = hashlib.blake2b(name.encode(), digest_size=8, key=key).digest()
    return int.from_bytes(digest, "little", signed=True)


def post_row(rec: dict[str, Any], key: bytes) -> tuple:
    meta = rec.get("_meta") or {}
    return (
        _base36(rec.get("id")),
        rec.get("subreddit"),
        rec.get("created_utc"),
        meta.get("retrieved_2nd_on"),
        _author_hash(rec.get("author"), key),
        rec.get("title"),
        rec.get("selftext"),
        rec.get("is_self"),
        rec.get("domain"),
        rec.get("post_hint"),
        rec.get("is_video"),
        bool(rec.get("is_gallery")),
        rec.get("poll_data") is not None,
        rec.get("crosspost_parent") is not None,
        rec.get("over_18"),
        rec.get("spoiler"),
        rec.get("stickied"),
        rec.get("distinguished"),
        rec.get("locked"),
        rec.get("link_flair_text"),
        rec.get("is_original_content"),
        rec.get("subreddit_subscribers"),
        rec.get("num_comments"),
        rec.get("score"),
        rec.get("upvote_ratio"),
        rec.get("removed_by_category"),
        meta.get("removal_type"),
        meta.get("was_deleted_later"),
        bool(rec.get("promoted")) or "ad_business" in rec,
    )


def comment_row(rec: dict[str, Any], key: bytes) -> tuple:
    parent = rec.get("parent_id") or ""
    body = rec.get("body") or ""
    return (
        rec.get("subreddit"),
        _base36(rec.get("link_id")),
        _base36(rec.get("id")),
        _base36(parent),
        parent.startswith("t3_"),
        rec.get("created_utc"),
        _author_hash(rec.get("author"), key),
        len(body),
        body in ("[removed]", "[deleted]"),
        rec.get("score"),
        rec.get("is_submitter"),
        rec.get("distinguished"),
    )


_KINDS = {"posts": (POST_SCHEMA, post_row), "comments": (COMMENT_SCHEMA, comment_row)}


def rows_to_table(schema: pa.Schema, rows: list[tuple]) -> pa.Table:
    """Field by field, because a dump can hold a wrong type in any field of any row."""
    columns = [list(column) for column in zip(*rows, strict=True)] if rows else [[] for _ in schema]
    arrays = []
    for field, values in zip(schema, columns, strict=True):
        if pa.types.is_floating(field.type):
            values = [float(v) if isinstance(v, int | float) else None for v in values]
        elif pa.types.is_integer(field.type):
            values = [v if isinstance(v, int) and not isinstance(v, bool) else None for v in values]
        elif pa.types.is_boolean(field.type):
            values = [None if v is None else bool(v) for v in values]
        elif pa.types.is_string(field.type):
            values = [v if isinstance(v, str) else None for v in values]
        arrays.append(pa.array(values, type=field.type))
    return pa.Table.from_arrays(arrays, schema=schema)


def _ignore_interrupts() -> None:
    """Ctrl+C reaches every process of the console: the workers finish their block, the main one stops."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)


def _write_part(kind: str, index: int, block: bytes, out_dir: str, key: bytes) -> None:
    schema, build = _KINDS[kind]
    rows, bad = [], 0
    for line in block.split(b"\n"):
        if not line:
            continue
        try:
            rows.append(build(orjson.loads(line), key))
        except orjson.JSONDecodeError:
            bad += 1
    table = rows_to_table(schema, rows).replace_schema_metadata({b"bad_lines": str(bad).encode()})
    target = Path(out_dir) / f"part-{index:05d}.parquet"
    temporary = target.with_suffix(".tmp")
    pq.write_table(table, temporary, compression="zstd", row_group_size=250_000)
    os.replace(temporary, target)


def iter_blocks(path: Path) -> Iterator[bytes]:
    """Blocks of whole lines from a .zst or a plain text file."""
    carry = b""
    with path.open("rb") as raw:
        reader: Any = raw
        if path.suffix == ".zst":
            reader = zstandard.ZstdDecompressor(max_window_size=2**31).stream_reader(raw, read_size=2**24)
        while chunk := reader.read(BLOCK_BYTES):
            data = carry + chunk
            cut = data.rfind(b"\n")
            if cut < 0:
                carry = data
                continue
            yield data[: cut + 1]
            carry = data[cut + 1 :]
    if carry.strip():
        yield carry


def run_pass(kind: str, source: Path, out_dir: Path, key: bytes, workers: int) -> dict[str, int]:
    """Write every missing part of one dump, and return its rows, bad lines and parts."""
    complete = out_dir / _COMPLETE
    if complete.exists():
        return json.loads(complete.read_text(encoding="utf-8"))

    out_dir.mkdir(parents=True, exist_ok=True)
    started = last_log = time.monotonic()
    resumed = 0
    pending: set[Future[None]] = set()
    with ProcessPoolExecutor(max_workers=workers, initializer=_ignore_interrupts) as pool:
        for index, block in enumerate(iter_blocks(source)):
            if (out_dir / f"part-{index:05d}.parquet").exists():
                resumed += 1
                continue
            while len(pending) >= workers + 2:
                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    future.result()
            pending.add(pool.submit(_write_part, kind, index, block, str(out_dir), key))
            if time.monotonic() - last_log >= 120:
                last_log = time.monotonic()
                log.info("%s: block %d, %d resumed from disk", source.name, index, resumed)
        for future in pending:
            future.result()

    stats = {"rows": 0, "bad_lines": 0, "parts": 0}
    for part in out_dir.glob("part-*.parquet"):
        meta = pq.read_metadata(part)
        stats["rows"] += meta.num_rows
        stats["bad_lines"] += int((meta.metadata or {}).get(b"bad_lines", b"0"))
        stats["parts"] += 1
    temporary = complete.with_suffix(".tmp")
    temporary.write_text(json.dumps(stats), encoding="utf-8")
    os.replace(temporary, complete)
    log.info(
        "%s: %d rows, %d bad lines, %d parts (%d resumed from disk) in %.0f s",
        source.name,
        stats["rows"],
        stats["bad_lines"],
        stats["parts"],
        resumed,
        time.monotonic() - started,
    )
    return stats
