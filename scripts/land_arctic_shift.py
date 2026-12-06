#!/usr/bin/env python3
"""Download the monthly Arctic Shift dumps and land them as Parquet under data/pipeline/staging.

One month at a time, newest first: download, prune, sort, check, write the manifest, delete the raw
files. Interrupt it however you like and run the same command again: it continues from what is on disk.

Every month in the magnet list:

    python scripts/land_arctic_shift.py

A range of months, or only what is landed so far:

    python scripts/land_arctic_shift.py --months 2025-01..2026-09
    python scripts/land_arctic_shift.py --status

A new month is one more line in scripts/arctic_shift_magnets.toml.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import sys
import time
import tomllib
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from utils.arctic_shift.dumps import load_author_key
from utils.arctic_shift.landing import Landing
from utils.arctic_shift.torrents import NotEnoughDisk, TorrentFetcher

log = logging.getLogger("land_arctic_shift")

SCRIPTS_DIR = Path(__file__).resolve().parent
GB = 10**9
# Room needed beyond a month's own download: its temporary parts, the sort's spill and the result.
WORK_HEADROOM_BYTES = 100 * GB
# The next month only starts downloading early when this much would still be free afterwards.
PREFETCH_HEADROOM_BYTES = 200 * GB
EXPORT_SOURCE = "r_startups"


def select_months(available: Iterable[str], spec: str | None) -> list[str]:
    """Newest first, so a run stopped halfway still leaves an unbroken recent window."""
    chosen = list(available)
    if spec is not None:
        first, _, last = spec.partition("..")
        chosen = [month for month in chosen if first <= month <= (last or first)]
        if not chosen:
            raise SystemExit(f"no month in the magnet list matches {spec!r}")
    return sorted(chosen, reverse=True)


def delete_files(paths: Iterable[Path]) -> None:
    """On Windows a closing torrent may take a moment to let go of its files."""
    for path in paths:
        for attempt in range(30):
            try:
                path.unlink(missing_ok=True)
                break
            except PermissionError:
                if attempt == 29:
                    log.warning("could not delete %s yet; the next run tries again", path)
                else:
                    time.sleep(2)


def land_months(
    landing: Landing, raw_dir: Path, months: list[str], fetcher, keep_raw: bool = False
) -> tuple[list[str], dict[str, str]]:
    """Land each month and return the landed and the failed; only a full disk stops the rest."""
    landed, failed, pending = [], {}, []
    for month in months:
        if not landing.is_landed(month):
            pending.append(month)
            continue
        shutil.rmtree(landing.work_dir(month), ignore_errors=True)
        if not keep_raw:
            delete_files(path for path in raw_dir.rglob(f"R[SC]_{month}.zst") if path.is_file())

    for position, month in enumerate(pending):
        log.info("%s: month %d of %d, waiting for its files", month, position + 1, len(pending))
        try:
            fetcher.start(month, WORK_HEADROOM_BYTES)
            if position + 1 < len(pending):
                try:  # the next month downloads while this one is processed: the two do not compete
                    fetcher.start(pending[position + 1], PREFETCH_HEADROOM_BYTES)
                except (NotEnoughDisk, ValueError) as error:
                    log.info("%s will not start early: %s", pending[position + 1], error)
            posts, comments = fetcher.wait(month, WORK_HEADROOM_BYTES)
            fetcher.release(month)
            landing.land_month(month, posts, comments, fetcher.infohash(month))
            if not keep_raw:
                delete_files((posts, comments))
            landed.append(month)
        except NotEnoughDisk:
            raise
        except Exception as error:  # a long unattended run should not end over one month's accident
            expected = isinstance(error, TimeoutError | ValueError)
            log.error("%s failed: %s", month, error, exc_info=not expected)
            failed[month] = str(error)
        finally:
            fetcher.release(month)
    return landed, failed


@contextmanager
def single_run(path: Path) -> Iterator[None]:
    """Two runs would write the same files. The lock is the system's, so it dies with the process."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        handle.seek(0)
        try:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit("another landing run is active; let it finish or stop it first") from None
        yield


def _yield_to_the_foreground() -> None:
    """Below normal priority, inherited by the workers, so the machine stays usable during a run."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.SetPriorityClass.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), 0x00004000)
    else:
        os.nice(10)


def _print_status(staging: Path, months: list[str]) -> None:
    landed = posts = comments = size = 0
    for month in months:
        path = staging / "manifests" / f"{month}.json"
        if not path.exists():
            print(f"{month}  {'in progress' if (staging / '.work' / month).exists() else 'pending'}")
            continue
        tables = json.loads(path.read_text(encoding="utf-8"))["tables"]
        month_size = sum(table["bytes"] for table in tables.values())
        landed += 1
        posts += tables["posts"]["rows"]
        comments += tables["comments"]["rows"]
        size += month_size
        print(
            f"{month}  landed  {tables['posts']['rows']:>12,} posts  "
            f"{tables['comments']['rows']:>13,} comments  {month_size / 1e9:6.1f} GB"
        )
    print(f"{landed} of {len(months)} months: {posts:,} posts, {comments:,} comments, {size / 1e9:.1f} GB")
    print(f"free disk: {shutil.disk_usage(staging.parents[2]).free / 1e9:.0f} GB")


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--months", help="YYYY-MM or YYYY-MM..YYYY-MM; default all")
    parser.add_argument("--status", action="store_true", help="show what is landed and exit")
    parser.add_argument("--keep-raw", action="store_true", help="keep the .zst files after landing")
    parser.add_argument("--workers", type=int, default=8, help="processes that parse the dumps (default 8)")
    parser.add_argument("--memory-gb", type=int, default=10, help="memory cap of the sort (default 10)")
    parser.add_argument(
        "--stall-minutes",
        type=int,
        default=120,
        help="skip a month whose torrent makes no progress for this long (default 120)",
    )
    parser.add_argument(
        "--magnets", type=Path, default=SCRIPTS_DIR / "arctic_shift_magnets.toml", help=argparse.SUPPRESS
    )
    parser.add_argument(
        "--data-root", type=Path, default=SCRIPTS_DIR.parent / "data" / "pipeline", help=argparse.SUPPRESS
    )
    args = parser.parse_args()

    magnets = tomllib.loads(args.magnets.read_text(encoding="utf-8"))["magnets"]
    months = select_months(magnets, args.months)
    raw_dir, staging = args.data_root / "raw", args.data_root / "staging" / "reddit"
    if args.status:
        _print_status(staging, months)
        return 0

    (staging / "logs").mkdir(parents=True, exist_ok=True)
    log_path = staging / "logs" / f"land-{datetime.now():%Y%m%d-%H%M%S}.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[logging.StreamHandler(sys.stderr), logging.FileHandler(log_path, encoding="utf-8")],
    )
    log.info("%d months selected, newest first; log in %s", len(months), log_path)

    with single_run(staging / ".run.lock"):
        _yield_to_the_foreground()
        landing = Landing(staging, load_author_key(), args.workers, args.memory_gb)
        landing.check_author_key()
        fetcher = TorrentFetcher(raw_dir, magnets, args.stall_minutes)
        try:
            posts = raw_dir / f"{EXPORT_SOURCE}_posts.jsonl"
            comments = raw_dir / f"{EXPORT_SOURCE}_comments.jsonl"
            # The exports stay in raw/: they are small, and no torrent could bring them back.
            if posts.exists() and comments.exists() and not landing.is_landed(f"export-{EXPORT_SOURCE}"):
                landing.land_export(EXPORT_SOURCE, posts, comments)
            landed, failed = land_months(landing, raw_dir, months, fetcher, args.keep_raw)
        except NotEnoughDisk as error:
            log.error("stopped: %s", error)
            return 2
        except KeyboardInterrupt:
            log.warning("interrupted; run the same command to continue")
            return 130
        finally:
            fetcher.close()

    log.info("%d landed in this run, %d failed", len(landed), len(failed))
    for month, reason in failed.items():
        log.error("%s: %s", month, reason)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
