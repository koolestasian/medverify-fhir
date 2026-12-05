"""Episode time and latency.

Clinical decisions, chart dates and trusted event timestamps read the episode clock, a fixed
UTC instant that advances only when the runner records an event. Latency is measured separately
with the monotonic clock and never enters a clinical comparison or a timestamp.
"""

from __future__ import annotations

import datetime as dt
import time
from dataclasses import dataclass, field


def parse_instant(text: str) -> dt.datetime:
    """An ISO 8601 instant with an explicit UTC offset of zero."""
    instant = dt.datetime.fromisoformat(text)
    if instant.tzinfo is None or instant.utcoffset() != dt.timedelta(0):
        raise ValueError(f"episode instant {text!r} must be UTC")
    return instant


def format_instant(instant: dt.datetime) -> str:
    return instant.astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch_seconds(text: str) -> int:
    """Whole seconds since the Unix epoch for a UTC instant; a fractional second is refused."""
    instant = parse_instant(text)
    if instant.microsecond:
        raise ValueError(f"episode instant {text!r} has a fractional second")
    return int((instant - dt.datetime(1970, 1, 1, tzinfo=dt.UTC)).total_seconds())


@dataclass
class EpisodeClock:
    """Deterministic episode time: the start instant plus whole seconds the runner advanced."""

    start: dt.datetime
    _offset: int = 0

    def __post_init__(self) -> None:
        if self.start.tzinfo is None or self.start.utcoffset() != dt.timedelta(0):
            raise ValueError("episode clock must start at a UTC instant")

    @classmethod
    def at(cls, text: str) -> EpisodeClock:
        return cls(parse_instant(text))

    def now(self) -> dt.datetime:
        return self.start + dt.timedelta(seconds=self._offset)

    def today(self) -> dt.date:
        return self.now().date()

    def advance(self, seconds: int) -> dt.datetime:
        if seconds < 0:
            raise ValueError("episode time never runs backwards")
        self._offset += seconds
        return self.now()

    def stamp(self) -> str:
        return format_instant(self.now())


@dataclass
class Stopwatch:
    """Monotonic latency, reported in microseconds."""

    _started: int = field(default_factory=time.monotonic_ns)

    def elapsed_us(self) -> int:
        return (time.monotonic_ns() - self._started) // 1000
