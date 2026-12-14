"""Acquire raw AMMPS HTML snapshots; inspect only pagination/listing structure."""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import fcntl
import hashlib
from html.parser import HTMLParser
import json
import logging
import os
from pathlib import Path
import time
from typing import NotRequired, TypedDict, cast
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx


SOURCES = {
    "medicines": "https://www.ammps.gov.ma/basesdedonnes/liste_marocaine_des_medicaments",
    "generics": "https://www.ammps.gov.ma/repertoire-medicaments-generiques",
    "withdrawn": "https://www.ammps.gov.ma/basesdedonnes/medicaments-retires",
}
USER_AGENT = "DrugInformationRAG-Snapshot/0.1 (sequential raw HTML acquisition)"
logger = logging.getLogger(__name__)
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}


class PageInspection(TypedDict):
    expected_page_count: int
    page_size: int
    reported_total_count: int
    content_sha256: str


class PageMetadata(TypedDict):
    page_size: int
    content_sha256: str
    encoding: str
    downloaded_at: str
    attempts: int
    size_bytes: int
    sha256: str


class FetchedPage(PageMetadata):
    expected_page_count: int
    reported_total_count: int


class FailedPage(TypedDict):
    error: str
    failed_at: str
    attempts: NotRequired[int]


class PendingPage(TypedDict):
    number: int
    metadata: PageMetadata


class SourceState(TypedDict):
    url: str
    expected_page_count: int | None
    downloaded_page_count: int
    reported_total_count: int | None
    status: str
    pages: dict[str, PageMetadata]
    pending_page: PendingPage | None
    failed_pages: dict[str, FailedPage]
    missing_page_ranges: list[list[int]]


class SnapshotManifest(TypedDict):
    version: int
    snapshot_id: str
    created_at: str
    completed_at: str | None
    status: str
    sources: dict[str, SourceState]
    updated_at: NotRequired[str]
    page_limit_per_source: NotRequired[int | None]
    error: NotRequired[str]


class SnapshotError(Exception):
    """A failed request, invalid snapshot, or unexpected source envelope."""


class PageEnvelope(HTMLParser):
    """Inspect navigation and fingerprint raw listing markup, never medicine fields."""

    def __init__(self, source: str) -> None:
        super().__init__(convert_charrefs=False)
        self.source = source
        self.stack: list[str] = []
        self.pagination_depth: int | None = None
        self.active_depth: int | None = None
        self.payload_depth: int | None = None
        self.active_text: list[str] = []
        self.active_markers = 0
        self.hrefs: list[str] = []
        self.payload: list[str] = []
        self.items = 0
        self.units = 0
        self.tables = 0
        self.result_depth: int | None = None
        self.total_depth: int | None = None
        self.total_text: list[str] = []
        self.total_markers = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        classes = (attributes.get("class") or "").split()
        if "ammps-results-count" in classes:
            self.result_depth = len(self.stack) + 1
        if self.result_depth is not None and tag == "strong":
            self.total_depth = len(self.stack) + 1
            self.total_markers += 1
        if "pagination" in classes:
            self.pagination_depth = len(self.stack) + 1
        if self.pagination_depth is not None:
            if attributes.get("aria-current") == "page":
                self.active_markers += 1
                self.active_depth = len(self.stack) + 1
            href = attributes.get("href")
            if tag == "a" and href:
                self.hrefs.append(href)
        root = ((self.source == "medicines" and attributes.get("id") == "medicamentsTable")
                or (self.source == "generics" and "rmmg-substance-card" in classes)
                or (self.source == "withdrawn" and "medicament-card" in classes))
        if root:
            self.units += 1
            self.payload_depth = len(self.stack) + 1
        if self.payload_depth is not None:
            # HTMLParser sets the raw start-tag text before invoking this callback.
            self.payload.append(cast(str, self.get_starttag_text()))
            if self.source == "medicines" and tag == "tr" and "tbody" in self.stack:
                self.items += 1
            elif self.source == "generics" and "rmmg-group-title" in classes:
                self.items += 1
            elif self.source == "withdrawn" and root and attributes.get("data-bs-target"):
                self.items += 1
            if tag == "table":
                self.tables += 1
        if tag not in VOID_TAGS:
            self.stack.append(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if self.payload_depth is not None:
            self.payload.append(f"</{tag}>")
        if tag not in self.stack:
            return
        depth = len(self.stack) - self.stack[::-1].index(tag)
        for name in ("pagination_depth", "active_depth", "payload_depth", "result_depth", "total_depth"):
            value = getattr(self, name)
            if value is not None and value >= depth:
                setattr(self, name, None)
        del self.stack[depth - 1:]

    def handle_data(self, data: str) -> None:
        if self.total_depth is not None:
            self.total_text.append(data)
        if self.active_depth is not None:
            self.active_text.append(data)
        if self.payload_depth is not None:
            self.payload.append(data)

    def handle_entityref(self, name: str) -> None:
        self.handle_data(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self.handle_data(f"&#{name};")


def inspect_page(body: bytes, encoding: str, source: str, number: int, expected: int | None,
                 page_size: int | None = None, reported_total: int | None = None) -> PageInspection:
    if not body.strip():
        raise SnapshotError("Empty response body")
    parser = PageEnvelope(source)
    try:
        parser.feed(body.decode(encoding))
        parser.close()
    except (UnicodeError, LookupError) as error:
        raise SnapshotError(f"Cannot inspect HTML encoding {encoding!r}") from error
    if parser.active_markers != 1 or "".join(parser.active_text).strip() != str(number):
        raise SnapshotError(f"Missing, ambiguous, or incorrect active page (requested {number})")
    if not parser.items or (source == "generics" and not parser.tables):
        raise SnapshotError("Empty or unrecognized source listing")
    pages = {number}
    origin = urlsplit(SOURCES[source])
    for href in parser.hrefs:
        link = urlsplit(urljoin(SOURCES[source], href))
        if (link.scheme, link.netloc, link.path) != (origin.scheme, origin.netloc, origin.path):
            raise SnapshotError("Pagination points outside the expected source")
        values = parse_qs(link.query).get("page", [])
        if len(values) != 1 or not values[0].isascii() or not values[0].isdigit() or int(values[0]) < 1:
            raise SnapshotError("Invalid pagination page number")
        pages.add(int(values[0]))
    visible_max = max(pages)
    if visible_max > 10000:
        raise SnapshotError("Unexpected pagination size (over 10000 pages)")
    if number == 1:
        page_count = visible_max
        if expected is not None and page_count != expected:
            raise SnapshotError(f"Page count changed: expected {expected}, observed {page_count}")
    else:
        if expected is None:
            raise SnapshotError("First page is required to establish page count")
        if visible_max > expected:
            raise SnapshotError(f"Page count changed: exposed page {visible_max} exceeds established {expected}")
        # Later navigation may expose only a sliding window, without the last page.
        page_count = expected
    total_text = "".join(parser.total_text).strip()
    if parser.total_markers != 1 or not total_text.isascii() or not total_text.isdigit():
        raise SnapshotError("Missing or ambiguous advertised result count")
    total = int(total_text)
    units = parser.items if source == "medicines" else parser.units
    if page_size is None:
        if number != 1:
            raise SnapshotError("First page is required to establish page size")
        page_size = units
    if total <= 0 or (total + page_size - 1) // page_size != page_count:
        raise SnapshotError("Pagination does not agree with advertised total/page size")
    if reported_total is not None and total != reported_total:
        raise SnapshotError(f"Advertised result count changed: {reported_total} -> {total}")
    expected_units = page_size if number < page_count else total - page_size * (page_count - 1)
    if units != expected_units:
        raise SnapshotError(f"Listing size mismatch: expected {expected_units}, observed {units}")
    return {"expected_page_count": page_count, "page_size": page_size, "reported_total_count": total,
            "content_sha256": hashlib.sha256("".join(parser.payload).encode("utf-8")).hexdigest()}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def atomic_write(path: Path, body: bytes) -> None:
    temporary = path.with_name(path.name + ".part")
    with temporary.open("wb") as output:
        output.write(body)
        output.flush()
        os.fsync(output.fileno())
    temporary.replace(path)


@contextmanager
def snapshot_lock(directory: Path) -> Generator[None]:
    # POSIX advisory lock is released even after a killed process; no stale lock cleanup.
    with (directory / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise SnapshotError("Snapshot is already being acquired by another process") from error
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


class SnapshotDownloader:
    def __init__(self, client: httpx.Client, *, sleep: Callable[[float], None] = time.sleep) -> None:
        self.client = client
        self.sleep = sleep
        self.requested = False
        self.attempts = 0

    def fetch(self, source: str, number: int, expected: int | None,
              page_size: int | None, reported_total: int | None) -> tuple[bytes, FetchedPage]:
        for attempt in range(1, 4):
            if self.requested:
                self.sleep(1.5)
            self.requested = True
            self.attempts = attempt
            response = None
            try:
                logger.info("Fetching %s page %d (attempt %d)", source, number, attempt)
                with self.client.stream("GET", SOURCES[source], params={"page": number},
                                        headers={"Accept-Encoding": "identity"}) as response:
                    if response.status_code == 429 or 500 <= response.status_code < 600:
                        transient = f"HTTP {response.status_code}"
                    else:
                        if response.status_code != 200:
                            raise SnapshotError(f"HTTP {response.status_code}; acquisition stopped")
                        media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                        if media_type != "text/html":
                            raise SnapshotError("Expected text/html Content-Type")
                        if response.headers.get("content-encoding", "identity").lower() != "identity":
                            raise SnapshotError("Unexpected Content-Encoding despite identity request")
                        body = response.read()
                        encoding = response.encoding or "utf-8"
                        inspection = inspect_page(body, encoding, source, number, expected, page_size, reported_total)
                        metadata: FetchedPage = {
                            **inspection, "encoding": encoding,
                            "downloaded_at": utc_now(), "attempts": attempt,
                            "size_bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}
                        return body, metadata
            except httpx.TransportError as error:
                transient = f"{type(error).__name__}: {error}"
            if attempt == 3:
                raise SnapshotError(f"Persistent transient failure after {attempt} attempts: {transient}")
            delay: float = 2 ** attempt
            if response is not None and response.headers.get("retry-after"):
                value = response.headers["retry-after"]
                try:
                    retry_after = float(value)
                except ValueError:
                    try:
                        retry_after = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
                    except (TypeError, ValueError, OverflowError):
                        retry_after = 0
                if retry_after > 60:
                    raise SnapshotError("Retry-After exceeds 60 seconds; resume later")
                delay = max(delay, retry_after)
            logger.warning("%s; backing off %.1fs", transient, delay)
            self.sleep(delay)
        raise AssertionError("Unreachable")

    @staticmethod
    def refresh(state: SourceState) -> None:
        expected = state["expected_page_count"]
        state["downloaded_page_count"] = len(state["pages"])
        ranges: list[list[int]] = []
        if expected is None:
            ranges = [[1, 1]]  # Page 1 is required; the remaining extent is still unknown.
        else:
            start = 1
            for number in sorted(int(key) for key in state["pages"]):
                if not 1 <= number <= expected:
                    raise SnapshotError("Downloaded page outside expected range")
                if start < number:
                    ranges.append([start, number - 1])
                start = number + 1
            if start <= expected:
                ranges.append([start, expected])
        state["missing_page_ranges"] = ranges
        state["status"] = "complete" if expected is not None and not ranges else "in_progress"

    @staticmethod
    def save(directory: Path, manifest: SnapshotManifest) -> None:
        manifest["updated_at"] = utc_now()
        atomic_write(directory / "manifest.json", (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))

    def acquire(self, root: Path = Path("raw_data/ammps/snapshots"), *, resume: Path | None = None,
                page_limit: int | None = None) -> Path:
        if page_limit is not None and (type(page_limit) is not int or page_limit < 1):
            raise ValueError("Page limit must be a positive integer")
        if resume is None:
            snapshot_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
            directory = root / snapshot_id
            directory.mkdir(parents=True, exist_ok=False)
            manifest: SnapshotManifest = {"version": 2, "snapshot_id": snapshot_id, "created_at": utc_now(),
                        "completed_at": None, "status": "in_progress", "sources": {
                            name: {"url": url, "expected_page_count": None, "downloaded_page_count": 0,
                                   "reported_total_count": None,
                                   "status": "pending", "pages": {}, "pending_page": None, "failed_pages": {}, "missing_page_ranges": [[1, 1]]}
                            for name, url in SOURCES.items()}}
            for name in SOURCES:
                (directory / name).mkdir()
            self.save(directory, manifest)
        else:
            directory = resume
        logger.info("Snapshot directory: %s", directory)
        if json.loads((directory / "manifest.json").read_text()).get("status") == "complete":
            raise SnapshotError("Completed snapshots are immutable; create a new snapshot")
        with snapshot_lock(directory):
            manifest = json.loads((directory / "manifest.json").read_text())
            if manifest.get("status") == "complete":
                raise SnapshotError("Completed snapshots are immutable; create a new snapshot")
            if manifest.get("version") != 2:
                raise SnapshotError("Unsupported manifest version; create a new snapshot (no legacy migration)")
            if (manifest.get("snapshot_id") != directory.name
                    or set(manifest.get("sources", {})) != set(SOURCES)
                    or any(manifest["sources"][name]["url"] != url for name, url in SOURCES.items())):
                raise SnapshotError("Manifest identity or sources do not match this downloader")
            manifest["status"] = "in_progress"
            manifest["page_limit_per_source"] = page_limit
            manifest.pop("error", None)
            current_source = None
            current_number = None
            try:
                for source, state in manifest["sources"].items():
                    current_source, current_number = source, None
                    # Trust a cache entry only after checksum, envelope, count, and uniqueness checks.
                    hashes: set[str] = set()
                    pending = state["pending_page"]
                    if pending is not None:
                        state["pages"][str(pending["number"])] = pending["metadata"]
                        state["pending_page"] = None
                    # Nominal page size is retained on pages, not duplicated on the source.
                    page_size = next((state["pages"][key]["page_size"]
                                      for key in sorted(state["pages"], key=int)), None)
                    for key, entry in sorted(list(state["pages"].items()), key=lambda item: int(item[0])):
                        number = int(key)
                        path = directory / source / f"page-{number:04d}.html"
                        try:
                            body = path.read_bytes()
                            if len(body) != entry["size_bytes"] or hashlib.sha256(body).hexdigest() != entry["sha256"]:
                                raise SnapshotError("Cached page checksum/size mismatch")
                            inspection = inspect_page(body, entry["encoding"], source, number,
                                                    state["expected_page_count"], None if number == 1 else page_size,
                                                    state["reported_total_count"])
                            page_size = inspection["page_size"]
                            if (inspection["page_size"] != entry["page_size"]
                                    or inspection["content_sha256"] != entry["content_sha256"]):
                                raise SnapshotError("Cached page validation metadata mismatch")
                            if inspection["content_sha256"] in hashes:
                                raise SnapshotError("Repeated cached listing")
                            hashes.add(inspection["content_sha256"])
                            state["failed_pages"].pop(key, None)
                        except (OSError, SnapshotError) as error:
                            del state["pages"][key]
                            state["failed_pages"][key] = {"error": str(error), "failed_at": utc_now()}
                    self.refresh(state)
                    self.save(directory, manifest)
                    number = 1
                    while ((state["expected_page_count"] is None or number <= state["expected_page_count"])
                           and (page_limit is None or number <= page_limit)):
                        current_number = number
                        key = str(number)
                        if key not in state["pages"]:
                            self.attempts = 0
                            body, fetched = self.fetch(source, number, state["expected_page_count"],
                                                        page_size, state["reported_total_count"])
                            if fetched["content_sha256"] in hashes:
                                raise SnapshotError("Repeated listing payload on different pages")
                            state["expected_page_count"] = fetched["expected_page_count"]
                            state["reported_total_count"] = fetched["reported_total_count"]
                            metadata: PageMetadata = {
                                "page_size": fetched["page_size"],
                                "content_sha256": fetched["content_sha256"],
                                "encoding": fetched["encoding"],
                                "downloaded_at": fetched["downloaded_at"],
                                "attempts": fetched["attempts"],
                                "size_bytes": fetched["size_bytes"],
                                "sha256": fetched["sha256"],
                            }
                            page_size = metadata["page_size"]
                            # Journal metadata first so a renamed page can be adopted after a crash.
                            state["pending_page"] = {"number": number, "metadata": metadata}
                            self.save(directory, manifest)
                            atomic_write(directory / source / f"page-{number:04d}.html", body)
                            state["pages"][key] = metadata
                            state["pending_page"] = None
                            state["failed_pages"].pop(key, None)
                            hashes.add(metadata["content_sha256"])
                            self.refresh(state)
                            self.save(directory, manifest)
                        number += 1
                complete = all(state["status"] == "complete" for state in manifest["sources"].values())
                manifest["status"] = "complete" if complete else "partial"
                manifest["completed_at"] = utc_now() if complete else None
                self.save(directory, manifest)
            except (Exception, KeyboardInterrupt) as error:
                manifest["status"] = "interrupted" if isinstance(error, KeyboardInterrupt) else "failed"
                manifest["error"] = f"{type(error).__name__}: {error}"
                if current_source is not None:
                    state = manifest["sources"][current_source]
                    if current_number is not None:
                        state["failed_pages"][str(current_number)] = {
                            "error": manifest["error"], "attempts": self.attempts, "failed_at": utc_now()}
                    self.refresh(state)
                    state["status"] = manifest["status"]
                self.save(directory, manifest)
                raise
        return directory
