"""Process-local EMA pacing and cooldown; never used by BDPM HTTP requests."""

from collections.abc import Callable, Generator
from concurrent.futures import CancelledError
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math
import random
import re
from threading import BoundedSemaphore, Event, RLock
import time


@dataclass
class RcpHttpStatistics:
    requests: int = 0
    responses_429: int = 0
    additional_attempts: int = 0
    succeeded_after_retry: int = 0
    exhausted_acquisitions: int = 0
    # Sum of worker waiting times, not the wall duration of a global cooldown.
    retry_wait_seconds: float = 0.0


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class EmaHttpPolicy:
    """Shared admission state; the lock never covers network I/O or sleeping.

    Admission and publication of a 429 use the same short lock. Already admitted
    requests may finish. Every redirect/retry needs fresh admission, with no saved
    tokens or catch-up bursts. Inject clocks, sleep and jitter for offline tests.
    """

    def __init__(self, *, minimum_interval: float = 0.2, fallback_delay: float = 60.0,
                 max_attempts: int = 3, retry_status: int = 429,
                 max_concurrency: int = 5, max_backoff: float = 300.0,
                 monotonic: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep,
                 wall_clock: Callable[[], datetime] = _utcnow,
                 jitter: Callable[[float, float], float] = random.uniform) -> None:
        if any(not math.isfinite(value) or value < 0
               for value in (minimum_interval, fallback_delay, max_backoff)):
            raise ValueError('EMA intervals must be finite and nonnegative')
        if max_attempts < 1 or not 400 <= retry_status <= 599 or max_concurrency < 1:
            raise ValueError('Require positive EMA attempts/concurrency and an HTTP error retry status')
        self.minimum_interval = minimum_interval
        self.fallback_delay = fallback_delay
        self.max_attempts = max_attempts
        self.retry_status = retry_status
        self.max_concurrency = max_concurrency
        self.max_backoff = max_backoff
        self.user_agent = 'curl/8.18.0'
        self.monotonic = monotonic
        self.sleep = sleep
        self.wall_clock = wall_clock
        self.jitter = jitter
        self._lock = RLock()
        self._slots = BoundedSemaphore(max_concurrency)
        self._last_start: float | None = None
        self._cooldown_until = float('-inf')

    def _retry_delay(self, header: str | None, attempt: int = 0) -> float:
        value = (header or '').strip()
        if re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', value):
            try:
                seconds = float(value)
                if math.isfinite(seconds):
                    return seconds
            except ValueError:
                pass
        try:
            instant = parsedate_to_datetime(value)
            if instant.tzinfo is not None and instant.utcoffset() is not None:
                return max(0.0, (instant - self.wall_clock()).total_seconds())
        except (ValueError, TypeError, OverflowError):
            pass
        delay = min(self.fallback_delay, self.max_backoff)
        for _ in range(attempt):
            delay = min(delay * 2, self.max_backoff)
            if delay == self.max_backoff:
                break
        return self.jitter(delay / 2, delay)

    def cooldown(self, header: str | None, *, attempt: int = 0) -> None:
        with self._lock:
            self._cooldown_until = max(self._cooldown_until,
                                       self.monotonic() + self._retry_delay(header, attempt))

    @contextmanager
    def request(self, statistics: RcpHttpStatistics, *,
                on_wait: Callable[[float, bool], None] | None = None,
                cancelled: Event | None = None) -> Generator[None, None, None]:
        while not self._slots.acquire(timeout=0.05):
            if cancelled is not None and cancelled.is_set():
                raise CancelledError('RCP batch stopped')
        try:
            while True:
                if cancelled is not None and cancelled.is_set():
                    raise CancelledError('RCP batch stopped')
                with self._lock:
                    now = self.monotonic()
                    interval = now if self._last_start is None else self._last_start + self.minimum_interval
                    cooldown_until = self._cooldown_until
                    wait = max(interval, cooldown_until) - now
                    if wait <= 0:
                        self._last_start = now
                        break
                if on_wait is not None:
                    on_wait(wait, cooldown_until > now)
                # Real waits are interruptible; injected test sleepers advance their clocks.
                if cancelled is not None and self.sleep is time.sleep:
                    cancelled.wait(wait)
                else:
                    self.sleep(wait)
                statistics.retry_wait_seconds += min(
                    max(0.0, self.monotonic() - now), max(0.0, cooldown_until - now))
            yield
        finally:
            self._slots.release()


DEFAULT_EMA_POLICY = EmaHttpPolicy()
