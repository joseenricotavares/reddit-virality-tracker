"""Monthly Arctic Shift dumps through BitTorrent, one session for the whole run.

No resume data is kept. After an interruption libtorrent checks what is on disk against the piece
hashes, which takes a minute or two and leaves no state that can go stale; the same check is what
proves a file already present is whole.
"""

from __future__ import annotations

import logging
import re
import shutil
import time
from pathlib import Path, PurePosixPath

import libtorrent as lt

log = logging.getLogger(__name__)

_CHECKING = (lt.torrent_status.checking_files, lt.torrent_status.checking_resume_data)


class NotEnoughDisk(Exception):
    """No other month would go better: this one stops the run."""


def infohash_of(magnet: str) -> str:
    return re.search(r"btih:([0-9A-Za-z]+)", magnet).group(1).lower()


def month_file_priorities(paths: list[str], month: str) -> tuple[list[int], dict[str, str]]:
    """Only the month's two files, by name, so a bundle of many months works like a monthly torrent."""
    wanted = {f"RS_{month}.zst": "posts", f"RC_{month}.zst": "comments"}
    priorities, chosen = [], {}
    for path in paths:
        kind = wanted.get(PurePosixPath(path.replace("\\", "/")).name)
        priorities.append(4 if kind else 0)
        if kind:
            chosen[kind] = path
    if len(chosen) != 2:
        raise ValueError(f"the torrent of {month} does not hold its two files: found {sorted(chosen)}")
    return priorities, chosen


class TorrentFetcher:
    """Keeps a torrent for each month that has started, and waits for them one at a time."""

    def __init__(self, raw_dir: Path, magnets: dict[str, str], stall_minutes: int) -> None:
        self._raw = raw_dir
        self._cache = raw_dir / ".torrents"
        self._magnets = magnets
        self._stall_seconds = stall_minutes * 60
        self._handles: dict[str, lt.torrent_handle] = {}
        self._chosen: dict[str, dict[str, str]] = {}
        self._cache.mkdir(parents=True, exist_ok=True)
        self._session = lt.session(
            {
                "listen_interfaces": "0.0.0.0:6881,[::]:6881",
                "enable_dht": True,
                "enable_lsd": True,
                "enable_upnp": True,
                "enable_natpmp": True,
                "alert_mask": 0,
            }
        )

    def infohash(self, month: str) -> str:
        return infohash_of(self._magnets[month])

    def start(self, month: str, reserve_bytes: int) -> None:
        """Begin a month without waiting for its data; the session downloads on its own threads."""
        handle = self._add(month)
        deadline = time.monotonic() + 120
        while not self._select_files(month, handle, reserve_bytes) and time.monotonic() < deadline:
            time.sleep(2)

    def wait(self, month: str, reserve_bytes: int) -> tuple[Path, Path]:
        """Block until the month's two files are complete and hash-checked; return posts and comments."""
        handle = self._add(month)
        best: tuple[int, int] = (-1, -1)
        moved_at = logged_at = time.monotonic()
        while True:
            selected = self._select_files(month, handle, reserve_bytes)
            status = handle.status()
            if status.errc.value():
                raise RuntimeError(f"the torrent of {month} reported: {status.errc.message()}")
            if selected and status.is_finished and status.total_wanted_done == status.total_wanted:
                chosen = self._chosen[month]
                return self._raw / chosen["posts"], self._raw / chosen["comments"]

            now = time.monotonic()
            progress = (status.total_wanted_done, status.progress_ppm)
            if progress > best or status.state in _CHECKING:
                best, moved_at = max(best, progress), now
            elif now - moved_at > self._stall_seconds:
                raise TimeoutError(
                    f"no progress on the torrent of {month} for {self._stall_seconds // 60} min, "
                    f"{status.num_peers} peers"
                )
            if now - logged_at >= 60:
                logged_at = now
                log.info(
                    "%s: %s %.1f%%, %.1f MB/s, %d peers",
                    month,
                    status.state,
                    status.progress * 100,
                    status.download_rate / 1e6,
                    status.num_peers,
                )
            time.sleep(2)

    def release(self, month: str) -> None:
        """Stop the month's torrent, closing its files; nothing is deleted here."""
        handle = self._handles.pop(month, None)
        if handle is not None:
            self._session.remove_torrent(handle)
        self._chosen.pop(month, None)

    def close(self) -> None:
        for month in list(self._handles):
            self.release(month)

    def _add(self, month: str) -> lt.torrent_handle:
        if month in self._handles:
            return self._handles[month]
        params = lt.parse_magnet_uri(self._magnets[month])
        params.save_path = str(self._raw)
        # No payload until the month's files are chosen: a bundle would otherwise start on all of them.
        params.flags |= lt.torrent_flags.upload_mode
        cached = self._cache / f"{self.infohash(month)}.torrent"
        if cached.exists():
            params.ti = lt.torrent_info(str(cached))
        self._handles[month] = self._session.add_torrent(params)
        return self._handles[month]

    def _select_files(self, month: str, handle: lt.torrent_handle, reserve_bytes: int) -> bool:
        if month in self._chosen:
            return True
        if not handle.status().has_metadata:
            return False
        info = handle.torrent_file()
        layout = info.layout()
        paths = [layout.file_path(index) for index in range(layout.num_files())]
        priorities, chosen = month_file_priorities(paths, month)
        missing = sum(
            layout.file_size(index)
            for index, priority in enumerate(priorities)
            if priority and not (self._raw / paths[index]).exists()
        )
        free = shutil.disk_usage(self._raw).free
        if free < missing + reserve_bytes:
            raise NotEnoughDisk(
                f"{month} needs {(missing + reserve_bytes) // 10**9} GB, {free // 10**9} GB are free"
            )
        handle.prioritize_files(priorities)
        handle.unset_flags(lt.torrent_flags.upload_mode)
        cached = self._cache / f"{self.infohash(month)}.torrent"
        if not cached.exists():
            cached.write_bytes(lt.bencode(lt.create_torrent(info).generate()))
        self._chosen[month] = chosen
        return True
