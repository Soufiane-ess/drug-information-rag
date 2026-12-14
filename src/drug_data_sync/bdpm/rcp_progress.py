"""Small thread-safe CLI progress indicator; never writes to stdout."""

from collections.abc import Callable, Iterable
from threading import Lock
import time
from typing import TextIO

from drug_data_sync.bdpm.rcp_resolver import RcpResolutionResult


DocumentKey = str | tuple[str, bool]


def _duration(seconds: float) -> str:
    value = max(0, int(seconds))
    return f'{value // 3600:02}:{value // 60 % 60:02}:{value % 60:02}'


class RcpProgress:
    """Count a CIS once, after all its distinct reference URLs finish persistence.

    Plain lines also work with tee and redirected stderr. Updates are bounded by
    time or five-percentage-point advances; waits and phase boundaries print once.
    """

    def __init__(self, stream: TextIO, *, monotonic: Callable[[], float] = time.monotonic) -> None:
        self.stream = stream
        self.monotonic = monotonic
        self.started = monotonic()
        self.interval = 5.0 if stream.isatty() else 10.0
        self._lock = Lock()
        self.total = 0
        self.completed = 0
        self.resolved = 0
        self.cache_hits = 0
        self.downloaded = 0
        self.failed = 0
        self._phase = 'resolution'
        self._resolution_done = True
        self._dynamic_total = False
        self._message = ''
        self._last_time = float('-inf')
        self._last_percent = -5.0
        self._pending: dict[str, set[DocumentKey]] = {}
        self._finished_urls: set[DocumentKey] = set()
        self._url_cis: dict[DocumentKey, set[str]] = {}

    def start(self, total: int) -> None:
        with self._lock:
            self.total = total
            self._render(force=True)

    def resolution_completed(self) -> None:
        with self._lock:
            self.resolved += 1
            self._render(force=self.resolved == self.total)

    def begin_ingestion(self) -> None:
        """Register resolutions incrementally while acquisitions are in progress."""
        with self._lock:
            self._phase = 'ingestion'
            self._resolution_done = False
            self._dynamic_total = self.total == 0
            self._render(force=True)

    def register(self, result: RcpResolutionResult,
                 url_keys: set[tuple[str, bool]] | None = None) -> None:
        with self._lock:
            urls: set[DocumentKey] = (set(url_keys) if url_keys is not None
                                      else {reference.url for reference in result.references})
            existing = self._pending.get(result.cis)
            if existing is not None:
                self.completed -= int(not existing)
                existing.update(urls - self._finished_urls)
            else:
                self._pending[result.cis] = urls - self._finished_urls
            for url in urls:
                self._url_cis.setdefault(url, set()).add(result.cis)
            self.completed += int(not self._pending[result.cis])
            if self._dynamic_total:
                self.total = len(self._pending)
            self._render()

    def resolution_finished(self) -> None:
        with self._lock:
            self._resolution_done = True
            if self.completed == self.total:
                self._message = 'complete'
            self._render(force=True)

    def acquiring(self, results: Iterable[RcpResolutionResult]) -> None:
        with self._lock:
            self._phase = 'ingestion'
            for result in results:
                self._pending.setdefault(result.cis, set()).update(reference.url for reference in result.references)
                for reference in result.references:
                    self._url_cis.setdefault(reference.url, set()).add(result.cis)
            self.total = len(self._pending)
            self.completed = sum(not pending for pending in self._pending.values())
            self._last_percent = -5.0
            self._render(force=True)

    def document_completed(self, url: DocumentKey, *, cache_hit: bool, failed: bool) -> None:
        with self._lock:
            if url in self._finished_urls:
                return
            self._finished_urls.add(url)
            self.cache_hits += int(cache_hit)
            self.downloaded += int(not cache_hit and not failed)
            self.failed += int(failed)
            for cis in self._url_cis.get(url, ()):
                pending = self._pending[cis]
                if url in pending:
                    pending.remove(url)
                    self.completed += int(not pending)
            if self.completed == self.total and self._resolution_done:
                self._message = 'complete'
            self._render(force=self.completed == self.total)

    def status(self, message: str, *, force: bool = True) -> None:
        with self._lock:
            self._message = message
            self._render(force=force)

    def _render(self, *, force: bool = False) -> None:
        now = self.monotonic()
        count = self.resolved if self._phase == 'resolution' else self.completed
        percent = 100.0 * count / self.total if self.total else 100.0
        if not force and now - self._last_time < self.interval and percent - self._last_percent < 5:
            return
        elapsed = max(0.0, now - self.started)
        eta = _duration(elapsed * (self.total - count) / count) if count else '?'
        if count == self.total and self._resolution_done:
            eta = '00:00:00'
        elif not self._resolution_done:
            eta = '?'
        line = (f'RCP {self._phase}: {count}/{self.total} ({percent:.0f}%) | '
                f'{_duration(elapsed)} elapsed | ETA {eta} | Cache hits: {self.cache_hits} | '
                f'Downloaded: {self.downloaded} | Failed: {self.failed}')
        if self._phase == 'ingestion':
            line += f' | Resolved: {self.resolved}'
        if self._message:
            line += ' | ' + self._message
        print(line, file=self.stream, flush=True)
        self._last_time = now
        self._last_percent = percent
