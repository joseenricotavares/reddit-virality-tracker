"""The script: the run over many months, with a downloader that needs no network, and the lock."""

from __future__ import annotations

import subprocess
import sys
import tomllib
from datetime import UTC, datetime
from pathlib import Path

import pytest
from conftest import MONTH_START, month_comments, month_posts, write_month
from land_arctic_shift import (
    PREFETCH_HEADROOM_BYTES,
    land_months,
    select_months,
    single_run,
)
from utils.arctic_shift.torrents import NotEnoughDisk, month_file_priorities


class FakeFetcher:
    def __init__(self, raw_dir: Path, fail: dict[str, Exception] | None = None) -> None:
        self.raw_dir = raw_dir
        self.fail = fail or {}
        self.started: list[str] = []
        self.released: list[str] = []

    def start(self, month: str, reserve_bytes: int) -> None:
        self.started.append(month)

    def wait(self, month: str, reserve_bytes: int) -> tuple[Path, Path]:
        if month in self.fail:
            raise self.fail[month]
        year, number = int(month[:4]), int(month[5:7])
        shift = int(datetime(year, number, 1, tzinfo=UTC).timestamp()) - MONTH_START
        return write_month(self.raw_dir, month, month_posts(shift), month_comments(shift))

    def release(self, month: str) -> None:
        self.released.append(month)

    def infohash(self, month: str) -> str:
        return "abc123"


def _zst_files(raw_dir: Path) -> list[Path]:
    return list(raw_dir.rglob("*.zst"))


def test_months_run_newest_first_and_ranges_are_inclusive():
    available = ["2024-04", "2024-05", "2024-06", "2024-07"]
    assert select_months(available, None) == ["2024-07", "2024-06", "2024-05", "2024-04"]
    assert select_months(available, "2024-05..2024-06") == ["2024-06", "2024-05"]
    assert select_months(available, "2024-04") == ["2024-04"]


def test_a_month_outside_the_list_is_refused():
    with pytest.raises(SystemExit):
        select_months(["2024-04"], "2020-01")


def test_the_real_magnet_list_has_one_torrent_per_month():
    path = Path(__file__).resolve().parents[1] / "arctic_shift_magnets.toml"
    magnets = tomllib.loads(path.read_text(encoding="utf-8"))["magnets"]
    assert len(set(magnets.values())) == len(magnets) == 30
    assert all(magnet.startswith("magnet:?xt=urn:btih:") for magnet in magnets.values())


def test_the_raw_files_go_after_landing(landing, raw_dir):
    landed, failed = land_months(landing, raw_dir, ["2026-09"], FakeFetcher(raw_dir))
    assert (landed, failed) == (["2026-09"], {})
    assert not _zst_files(raw_dir)


def test_keep_raw_keeps_them_until_the_next_normal_run(landing, raw_dir):
    land_months(landing, raw_dir, ["2026-09"], FakeFetcher(raw_dir), keep_raw=True)
    assert len(_zst_files(raw_dir)) == 2
    fetcher = FakeFetcher(raw_dir)
    landed, _ = land_months(landing, raw_dir, ["2026-09"], fetcher)
    assert landed == []
    assert fetcher.started == []
    assert not _zst_files(raw_dir)


def test_a_failure_only_costs_its_own_month(landing, raw_dir):
    fetcher = FakeFetcher(raw_dir, {"2026-08": TimeoutError("no progress")})
    landed, failed = land_months(landing, raw_dir, ["2026-09", "2026-08", "2026-07"], fetcher)
    assert landed == ["2026-09", "2026-07"]
    assert list(failed) == ["2026-08"]
    assert not landing.is_landed("2026-08")
    assert "2026-08" in fetcher.released


def test_a_full_disk_stops_everything(landing, raw_dir):
    fetcher = FakeFetcher(raw_dir, {"2026-08": NotEnoughDisk("no room")})
    with pytest.raises(NotEnoughDisk):
        land_months(landing, raw_dir, ["2026-08", "2026-07"], fetcher)
    assert not landing.is_landed("2026-07")


def test_the_next_month_starts_early_and_no_room_for_it_is_no_failure(landing, raw_dir):
    class NoRoomForTheNext(FakeFetcher):
        def start(self, month: str, reserve_bytes: int) -> None:
            super().start(month, reserve_bytes)
            if reserve_bytes == PREFETCH_HEADROOM_BYTES:
                raise NotEnoughDisk("no room to start early")

    fetcher = NoRoomForTheNext(raw_dir)
    landed, failed = land_months(landing, raw_dir, ["2026-09", "2026-08"], fetcher)
    assert fetcher.started[:2] == ["2026-09", "2026-08"]
    assert landed == ["2026-09", "2026-08"]
    assert failed == {}


def test_only_the_months_files_are_picked_from_a_torrent():
    paths = [
        "reddit/comments/RC_2024-02.zst",
        "reddit/comments/RC_2024-03.zst",
        "reddit/submissions/RS_2024-02.zst",
        "reddit/submissions/RS_2024-03.zst",
    ]
    priorities, chosen = month_file_priorities(paths, "2024-03")
    assert [bool(priority) for priority in priorities] == [False, True, False, True]
    assert chosen["posts"] == "reddit/submissions/RS_2024-03.zst"


def test_a_torrent_without_the_months_files_is_refused():
    with pytest.raises(ValueError):
        month_file_priorities(["reddit/comments/RC_2026-09.zst"], "2026-09")


def test_a_second_run_is_refused_while_one_is_active(tmp_path: Path):
    lock = tmp_path / "staging" / ".run.lock"
    with single_run(lock):
        with pytest.raises(SystemExit):
            with single_run(lock):
                pass
    with single_run(lock):
        pass


def test_a_killed_run_leaves_no_stale_lock(tmp_path: Path):
    lock = tmp_path / ".run.lock"
    code = """
import os, sys
from pathlib import Path

sys.path.insert(0, sys.argv[2])
from land_arctic_shift import single_run

with single_run(Path(sys.argv[1])):
    os._exit(9)
"""
    scripts_dir = str(Path(__file__).resolve().parents[1])
    done = subprocess.run([sys.executable, "-c", code, str(lock), scripts_dir], check=False)
    assert done.returncode == 9
    with single_run(lock):
        pass
