"""Explicit offline/batch acquisition. Never call this module from medical requests."""

from collections.abc import Callable, Iterable
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timezone
import hashlib
import math
import re
from queue import Empty, Full, Queue
from threading import Event, Lock
from typing import TypeVar
from urllib.parse import urljoin

import httpx

from drug_data_sync.bdpm.rcp_catalog import RcpAcquisition, RcpAssociation, RcpDocumentCatalog
from drug_data_sync.bdpm.rcp_http import DEFAULT_EMA_POLICY, EmaHttpPolicy, RcpHttpStatistics
from drug_data_sync.bdpm.rcp_normalization import (
    BDPM_HTML_NORMALIZATION_VERSION, PDF_NORMALIZATION_VERSION, RcpNormalizationError, normalize_bdpm_html, validate_pdf,
)
from drug_data_sync.bdpm.rcp_progress import RcpProgress
from drug_data_sync.bdpm.rcp_resolver import (
    RcpResolutionResult, is_ema_document_url, is_bdpm_cis_page_url, bdpm_page_url,
)


# Serialize ingestion writes across both flows and concurrent ingester instances.
# Catalog connections are opened and closed inside the calling thread.
_PERSISTENCE_LOCK = Lock()
_QueueItem = TypeVar('_QueueItem')


@dataclass(frozen=True)
class RcpIngestionOutcome:
    acquisition: RcpAcquisition
    associations: tuple[RcpAssociation, ...]
    reused_acquisition_id: int | None = None

    @property
    def cache_hit(self) -> bool:
        return self.reused_acquisition_id is not None


@dataclass
class RcpCacheStatistics:
    hits: int = 0
    misses: int = 0
    downloads_avoided: int = 0


@dataclass(frozen=True)
class RcpIngestionResult:
    outcomes: tuple[RcpIngestionOutcome, ...]
    without_references: tuple[RcpResolutionResult, ...]
    bdpm_http: RcpHttpStatistics = field(default_factory=RcpHttpStatistics)
    ema_http: RcpHttpStatistics = field(default_factory=RcpHttpStatistics)
    cache: RcpCacheStatistics = field(default_factory=RcpCacheStatistics)

    @property
    def failures(self) -> tuple[RcpIngestionOutcome, ...]:
        """Download/RAW capture failures; normalization failures are separate."""
        return tuple(item for item in self.outcomes if item.acquisition.error_code is not None)

    @property
    def normalization_failures(self) -> tuple[RcpIngestionOutcome, ...]:
        return tuple(item for item in self.outcomes if item.acquisition.normalization_error is not None)

    @property
    def validated_documents(self) -> tuple[RcpIngestionOutcome, ...]:
        return tuple(item for item in self.outcomes if not item.cache_hit and item.acquisition.is_validated)


@dataclass(frozen=True)
class _DownloadTask:
    key: tuple[str, bool]
    associations: tuple[RcpAssociation, ...]


@dataclass(frozen=True)
class _DownloadResult:
    key: tuple[str, bool]
    acquisition: RcpAcquisition
    content: bytes | None
    statistics: RcpHttpStatistics
    reused_id: int | None = None


@dataclass
class _UrlState:
    associations: list[RcpAssociation]
    acquisition_id: int | None = None
    outcome: RcpIngestionOutcome | None = None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _allowed(url: str, association: RcpAssociation) -> bool:
    if association.source == 'BDPM' and association.document_type == 'HTML':
        return is_bdpm_cis_page_url(url, association.document_cis or association.cis)
    return (association.source == 'EMA' and association.document_type == 'PDF'
            and is_ema_document_url(url))


def _valid_reference(url: str, associations: tuple[RcpAssociation, ...]) -> bool:
    return not any(
        re.fullmatch(r'[0-9]{8}', a.cis) is None
        or re.fullmatch(r'[0-9]{8}', a.document_cis or a.cis) is None
        or (a.relation_type == 'DIRECT') != ((a.document_cis or a.cis) == a.cis)
        or a.source_page_url != bdpm_page_url(a.cis) or not _allowed(url, a)
        for a in associations)


class RcpDocumentIngester:
    """Streaming BDPM/EMA acquisition, with one coordinator for atomic persistence.

    Caller owns the thread-shareable HTTPX client and must keep it open until return.
    Only EMA uses the shared pacing/retry policy. Storage failures raise explicitly;
    completed documents remain committed. Custom transports/clocks must support threads.
    """

    def __init__(self, client: httpx.Client, catalog: RcpDocumentCatalog, *, snapshot_id: str,
                 timeout: float = 20.0, max_response_bytes: int = 32 * 1024 * 1024,
                 max_redirects: int = 5, clock: Callable[[], datetime] = _utcnow,
                 ema_policy: EmaHttpPolicy | None = None, missing_only: bool = False,
                 progress: RcpProgress | None = None, ema_workers: int = 5,
                 queue_capacity: int = 32) -> None:
        if not math.isfinite(timeout) or timeout <= 0 or max_response_bytes <= 0 or max_redirects < 0:
            raise ValueError('Require positive timeout/response limit and nonnegative redirect limit')
        if ema_workers < 1 or queue_capacity < 1:
            raise ValueError('Require positive EMA worker count and queue capacity')
        self.ema_workers = ema_workers
        self.queue_capacity = queue_capacity
        self.client = client
        self.catalog = catalog
        self.snapshot_id = snapshot_id
        self.timeout = timeout
        self.max_response_bytes = max_response_bytes
        self.max_redirects = max_redirects
        self.clock = clock
        self.ema_policy = ema_policy if ema_policy is not None else DEFAULT_EMA_POLICY
        self.missing_only = missing_only
        self.progress = progress

    def initialize(self) -> None:
        """Validate batch storage before HTTP, sharing the persistence lock."""
        with _PERSISTENCE_LOCK:
            self.catalog.initialize(self.snapshot_id)

    def ingest(self, results: Iterable[RcpResolutionResult]) -> RcpIngestionResult:
        """Consume resolutions progressively; only this coordinator owns CIS state.

        Bounded input/work/completion queues provide backpressure. The coordinator
        drains completions even while a work queue is full, so workers can always
        return their results. Report/URL metadata still grows with the corpus.
        """
        self.initialize()
        stopped = Event()
        incoming: Queue[RcpResolutionResult] = Queue(self.queue_capacity)
        html_queue: Queue[_DownloadTask] = Queue(self.queue_capacity)
        ema_queue: Queue[_DownloadTask] = Queue(self.queue_capacity)
        completed: Queue[_DownloadResult] = Queue(self.ema_workers + 1)
        states: dict[tuple[str, bool], _UrlState] = {}
        missing: list[RcpResolutionResult] = []
        bdpm_http, ema_http = RcpHttpStatistics(), RcpHttpStatistics()
        cache = RcpCacheStatistics()
        if self.progress is not None:
            self.progress.begin_ingestion()

        def put_until_stopped(queue: Queue[_QueueItem], value: _QueueItem) -> bool:
            while not stopped.is_set():
                try:
                    queue.put(value, timeout=0.05)
                    return True
                except Full:
                    pass
            return False

        def produce() -> None:
            iterator = iter(results)
            while not stopped.is_set():
                try:
                    result = next(iterator)
                except StopIteration:
                    return
                if not put_until_stopped(incoming, result):
                    return

        def worker(queue: Queue[_DownloadTask]) -> None:
            while not stopped.is_set():
                try:
                    task = queue.get(timeout=0.05)
                except Empty:
                    continue
                url, valid = task.key
                statistics = RcpHttpStatistics()
                cached = (self.catalog.reusable_acquisition(url, snapshot_id=self.snapshot_id)
                          if self.missing_only and valid else None)
                if cached is not None:
                    result = _DownloadResult(task.key, cached.acquisition, None, statistics, cached.id)
                else:
                    acquisition, content = self._download(url, task.associations, statistics, cancelled=stopped)
                    result = _DownloadResult(task.key, acquisition, content, statistics)
                if not put_until_stopped(completed, result):
                    return

        def persist(result: _DownloadResult) -> None:
            state = states[result.key]
            associations = tuple(state.associations)
            with _PERSISTENCE_LOCK:
                if result.reused_id is not None:
                    self.catalog.associate_existing(result.reused_id, snapshot_id=self.snapshot_id,
                                                    associations=associations)
                    acquisition_id = result.reused_id
                    cache.hits += 1
                    cache.downloads_avoided += 1
                else:
                    acquisition_id = self.catalog.record(self.snapshot_id, result.acquisition,
                                                         associations, result.content)
                    if self.missing_only:
                        cache.misses += 1
            # Publish completion only after commit; later CIS reuse this exact ID,
            # including failed acquisitions, without searching historical successes.
            state.acquisition_id = acquisition_id
            state.outcome = RcpIngestionOutcome(result.acquisition, associations, result.reused_id)
            total = ema_http if associations[0].source == 'EMA' else bdpm_http
            for item in fields(RcpHttpStatistics):
                setattr(total, item.name, getattr(total, item.name) + getattr(result.statistics, item.name))
            if self.progress is not None:
                self.progress.document_completed(result.key,
                    cache_hit=state.outcome.cache_hit, failed=result.acquisition.error_code is not None)

        def drain() -> None:
            while True:
                try:
                    result = completed.get_nowait()
                except Empty:
                    break
                persist(result)
            for future in workers:
                if future.done():
                    future.result()  # Propagate worker exceptions, including interrupts.
            if producer.done():
                producer.result()

        def register(result: RcpResolutionResult) -> None:
            entries: list[tuple[tuple[str, bool], RcpAssociation]] = []
            if not result.references:
                missing.append(result)
            for reference in result.references:
                association = RcpAssociation(result.cis, result.source_page_url,
                    reference.source, reference.document_type, reference.language, result.status,
                    result.reason, reference.document_cis or result.cis, reference.relation_type,
                    reference.resolution_method, reference.generic_group_id)
                # Invalid provenance must never join a valid document/cache hit.
                # Keep a separate, no-HTTP failure outcome for rejected references.
                key = (reference.url, _valid_reference(reference.url, (association,)))
                entries.append((key, association))
            for key, association in entries:
                if key in states:
                    state = states[key]
                    if association in state.associations:
                        continue
                    if state.outcome is not None:
                        assert state.acquisition_id is not None
                        with _PERSISTENCE_LOCK:
                            self.catalog.associate_existing(state.acquisition_id,
                                snapshot_id=self.snapshot_id, associations=(association,))
                        state.outcome = replace(state.outcome,
                                                associations=(*state.outcome.associations, association))
                    state.associations.append(association)
                    continue
                states[key] = _UrlState([association])
                queue = ema_queue if association.source == 'EMA' else html_queue
                task = _DownloadTask(key, (association,))
                while True:
                    drain()
                    try:
                        queue.put(task, timeout=0.01)
                        break
                    except Full:
                        pass
            # Register progress after late associations commit. Downloads that
            # finished while enqueueing are already tracked by their task keys.
            if self.progress is not None:
                self.progress.register(result, {key for key, _ in entries})

        with ThreadPoolExecutor(max_workers=self.ema_workers + 2,
                                thread_name_prefix='rcp-pipeline') as executor:
            try:
                producer = executor.submit(produce)
                workers = [executor.submit(worker, html_queue)]
                workers.extend(executor.submit(worker, ema_queue) for _ in range(self.ema_workers))
                resolution_finished = False
                while True:
                    drain()
                    try:
                        result = incoming.get(timeout=0.01)
                    except Empty:
                        if producer.done():
                            producer.result()
                            if not resolution_finished:
                                resolution_finished = True
                                if self.progress is not None:
                                    self.progress.resolution_finished()
                            if all(state.outcome is not None for state in states.values()):
                                break
                    else:
                        register(result)
            finally:
                # Release producers, queue writers and EMA cooldown waiters on any
                # failure. Already running HTTP calls finish under their I/O timeout.
                stopped.set()
        outcomes = [state.outcome for state in states.values() if state.outcome is not None]
        outcomes.sort(key=lambda item: (item.acquisition.source_url, item.acquisition.error_code or ''))
        return RcpIngestionResult(tuple(outcomes), tuple(missing), bdpm_http, ema_http, cache)

    def _download(self, url: str, associations: tuple[RcpAssociation, ...],
                  statistics: RcpHttpStatistics, *,
                  cancelled: Event | None = None) -> tuple[RcpAcquisition, bytes | None]:
        ema = associations[0].source == 'EMA'
        attempts = self.ema_policy.max_attempts if ema else 1
        for attempt in range(attempts):
            if attempt:
                statistics.additional_attempts += 1
            if attempt and self.progress is not None:
                self.progress.status(f'EMA retry {attempt + 1}/{attempts}')
            acquisition, content = self._download_once(url, associations, statistics, cancelled=cancelled, attempt=attempt)
            if not (ema and acquisition.error_code == 'HTTP_ERROR'
                    and acquisition.http_status == self.ema_policy.retry_status):
                if attempt and acquisition.is_validated:
                    statistics.succeeded_after_retry += 1
                return acquisition, content
            if attempt + 1 == attempts:
                statistics.exhausted_acquisitions += 1
                return replace(acquisition, error_message=f'HTTP {acquisition.http_status} after {attempts} attempts'), content
        raise AssertionError('Unreachable retry loop')

    def _download_once(self, url: str, associations: tuple[RcpAssociation, ...],
                       statistics: RcpHttpStatistics, *,
                       cancelled: Event | None = None, attempt: int = 0) -> tuple[RcpAcquisition, bytes | None]:
        current = url
        status: int | None = None
        response_url: str | None = None
        content_type: str | None = None
        instant = self.clock()
        if instant.tzinfo is None or instant.utcoffset() is None:
            raise ValueError('The ingestion clock must return a timezone-aware datetime')
        timestamp = instant.astimezone(timezone.utc).isoformat()

        def failure(code: str, message: str) -> tuple[RcpAcquisition, None]:
            return RcpAcquisition(url, response_url, timestamp, content_type, None, status, code, message), None

        if not _valid_reference(url, associations):
            return failure('INVALID_REFERENCE', 'Expected an official document and canonical CIS source page')
        try:
            for redirect in range(self.max_redirects + 1):
                if cancelled is not None and cancelled.is_set():
                    raise CancelledError('RCP batch stopped')
                status = None
                response_url = None
                content_type = None
                policy = self.ema_policy if associations[0].source == 'EMA' else None

                def on_wait(seconds: float, cooldown: bool) -> None:
                    if self.progress is not None:
                        label = f'HTTP {self.ema_policy.retry_status} cooldown' if cooldown else 'throttling'
                        self.progress.status(f'EMA {label}: waiting {seconds:.1f}s')

                with (policy.request(statistics, on_wait=on_wait, cancelled=cancelled) if policy is not None else nullcontext()):
                    if self.progress is not None:
                        self.progress.status(f'{associations[0].source} downloading', force=False)
                    statistics.requests += 1
                    with self.client.stream('GET', current, timeout=self.timeout, follow_redirects=False,
                        headers={'User-Agent': policy.user_agent if policy is not None else 'drug-information-rag/0.1 (offline RCP ingestion)',
                                 'Accept-Encoding': 'identity',
                                 'Accept': 'application/pdf' if associations[0].document_type == 'PDF' else 'text/html, application/xhtml+xml'}) as response:
                        status = response.status_code
                        if status == 429:
                            statistics.responses_429 += 1
                        if policy is not None and status == policy.retry_status:
                            policy.cooldown(response.headers.get('retry-after'), attempt=attempt)
                        response_url = str(response.url)
                        content_type = response.headers.get('content-type')
                        if status in (301, 302, 303, 307, 308):
                            location = response.headers.get('location')
                            if not location or redirect == self.max_redirects:
                                return failure('REDIRECT_ERROR', 'Missing Location or redirect limit exceeded')
                            target = urljoin(current, location)
                            if not all(_allowed(target, a) for a in associations):
                                return failure('REDIRECT_ERROR', 'Redirect outside the official document source')
                            current = target
                            continue
                        if status != 200:
                            return failure('HTTP_ERROR', f'HTTP {status}')
                        expected = ('application/pdf',) if associations[0].document_type == 'PDF' else ('text/html', 'application/xhtml+xml')
                        if (content_type or '').split(';', 1)[0].strip().lower() not in expected:
                            return failure('UNEXPECTED_CONTENT_TYPE', f'Expected {expected}, got {content_type!r}')
                        if response.headers.get('content-encoding', 'identity').lower() != 'identity':
                            return failure('UNEXPECTED_CONTENT_ENCODING', 'Server ignored Accept-Encoding: identity')
                        length = response.headers.get('content-length', '')
                        if length.isdecimal() and int(length) > self.max_response_bytes:
                            return failure('RESPONSE_TOO_LARGE', 'Content-Length exceeds limit')
                        body = bytearray()
                        for chunk in response.iter_bytes(chunk_size=65536):
                            if self.progress is not None:
                                self.progress.status(f'{associations[0].source} downloading', force=False)
                            body.extend(chunk)
                            if len(body) > self.max_response_bytes:
                                return failure('RESPONSE_TOO_LARGE', 'Response exceeds limit')
                        if length.isdecimal() and int(length) != len(body):
                            return failure('INVALID_DOCUMENT', 'Response length differs from Content-Length')
                        content = bytes(body)
                        raw_sha256 = hashlib.sha256(content).hexdigest()
                        normalized_sha256: str | None = raw_sha256
                        normalization_version = PDF_NORMALIZATION_VERSION
                        normalization_error: str | None = None
                        if associations[0].document_type == 'PDF':
                            try:
                                validate_pdf(content)
                            except RcpNormalizationError as exc:
                                return failure('INVALID_DOCUMENT', str(exc))
                        else:
                            normalization_version = BDPM_HTML_NORMALIZATION_VERSION
                            normalized_sha256 = None
                            try:
                                normalized_sha256 = normalize_bdpm_html(content)
                            except RcpNormalizationError as exc:
                                normalization_error = str(exc)
                        return RcpAcquisition(url, response_url, timestamp, content_type,
                            raw_sha256, status, None, None, normalized_sha256,
                            normalization_version, normalization_error), content
        except httpx.TimeoutException as exc:
            return failure('TIMEOUT', str(exc))
        except httpx.HTTPError as exc:
            return failure('TRANSPORT_ERROR', f'{type(exc).__name__}: {exc}')
        except (httpx.InvalidURL, ValueError) as exc:
            return failure('REDIRECT_ERROR', str(exc))
        raise AssertionError('Unreachable redirect loop')
