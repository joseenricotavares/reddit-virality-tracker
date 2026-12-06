"""reddit-virality-tracker: early prediction of emerging viral Reddit posts."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("reddit_virality_tracker")
except PackageNotFoundError:  # pragma: no cover - a checkout that was never installed
    __version__ = "0.0.0"
