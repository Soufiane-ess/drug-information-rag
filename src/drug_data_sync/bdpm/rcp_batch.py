"""Exhaustive offline orchestration over CIS_bdpm, independent of CIS_COMPO."""

from collections import Counter
from collections.abc import Callable, Collection, Iterator
from dataclasses import asdict, dataclass, field
import json
import time
from typing import Literal

from drug_data_sync.bdpm.cis_repository import BdpmCisRepository
from drug_data_sync.bdpm.rcp_http import RcpHttpStatistics
from drug_data_sync.bdpm.rcp_ingestion import RcpCacheStatistics, RcpDocumentIngester, RcpIngestionResult
from drug_data_sync.bdpm.rcp_resolver import RcpResolutionResult, RcpResolutionStatus, RcpResolver


@dataclass(frozen=True)
class RcpBatchStatistics:
    total_cis_processed: int
    resolution_status_counts: dict[RcpResolutionStatus, int]
    cis_with_references: int
    cis_without_references: int
    total_rcp_references: int
    bdpm_html_references: int
    ema_pdf_references: int
    ema_language_distribution: dict[str, int]
    ingestion_attempts: int
    successful_acquisitions: int
    failed_acquisitions: int
    cis_with_successful_acquisition_this_run: int
    unique_documents_acquired_this_run: int
    references_sharing_request: int
    acquisitions_sharing_content: int
    # Cumulative local history for this population/snapshot, including earlier runs.
    cis_with_local_rcp: int
    unique_stored_documents: int
    total_raw_bytes: int
    direct_rcp_references: int = 0
    indirect_rcp_references: int = 0
    indirect_generic_references: int = 0
    indirect_imported_references: int = 0
    unique_logical_documents_acquired_this_run: int = 0
    unique_stored_logical_documents: int = 0
    normalization_failures: int = 0
    cis_raw_associations_without_validated_fingerprint: int = 0
    http_200_responses: int = 0
    validated_document_acquisitions: int = 0
    cis_with_validated_local_rcp: int = 0
    bdpm_http: RcpHttpStatistics = field(default_factory=RcpHttpStatistics)
    ema_http: RcpHttpStatistics = field(default_factory=RcpHttpStatistics)
    elapsed_seconds: float = 0.0
    cache: RcpCacheStatistics = field(default_factory=RcpCacheStatistics)


@dataclass(frozen=True)
class RcpBatchSelection:
    mode: Literal['EXHAUSTIVE', 'LIMITED', 'EXPLICIT_CIS']
    limit: int | None
    selected_cis: tuple[str, ...]


@dataclass(frozen=True)
class RcpBatchReport:
    snapshot_id: str
    selection: RcpBatchSelection
    statistics: RcpBatchStatistics
    resolutions: tuple[RcpResolutionResult, ...]
    ingestion: RcpIngestionResult

    def to_json(self) -> str:
        """Keep every CIS state and acquisition diagnostic; sort JSON keys reproducibly."""
        return json.dumps(asdict(self), ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)


def run_rcp_batch(*, resolver: RcpResolver, ingester: RcpDocumentIngester,
                  limit: int | None = None, cis_ids: Collection[str] | None = None,
                  monotonic: Callable[[], float] = time.monotonic) -> RcpBatchReport:
    """Resolve all snapshot CIS by default; optionally select a deterministic smoke test.

    Overlap resolution and bounded BDPM/EMA acquisition with batch-wide
    URL deduplication. Acquisitions commit independently. EMA alone retries its
    configured throttle status. Optional missing-only reuse never adds a runtime fallback.
    """
    started = monotonic()
    if limit is not None and cis_ids is not None:
        raise ValueError('Use either limit or cis_ids, not both')
    if limit is not None and limit <= 0:
        raise ValueError('limit must be greater than zero')
    snapshot_id = ingester.snapshot_id
    catalog = ingester.catalog
    repository = BdpmCisRepository(catalog.database, snapshot_id=snapshot_id)
    mode: Literal['EXHAUSTIVE', 'LIMITED', 'EXPLICIT_CIS']
    if cis_ids is not None:
        lookup = repository.get_many(cis_ids)
        if lookup.missing_cis:
            raise ValueError(f'CIS not present in snapshot {snapshot_id!r}: {", ".join(lookup.missing_cis)}')
        candidates = lookup.candidates
        mode = 'EXPLICIT_CIS'
    else:
        lookup = repository.get_all()
        candidates = lookup.candidates if limit is None else lookup.candidates[:limit]
        mode = 'EXHAUSTIVE' if limit is None else 'LIMITED'
    selection = RcpBatchSelection(mode, limit, tuple(candidate.cis for candidate in candidates))
    # Validate storage before any HTTP; enumeration already validated CIS provenance.
    ingester.initialize()
    resolutions_list: list[RcpResolutionResult] = []
    if ingester.progress is not None:
        ingester.progress.start(len(candidates))

    def resolve() -> Iterator[RcpResolutionResult]:
        for candidate in candidates:
            result = resolver.resolve(candidate)
            resolutions_list.append(result)
            if ingester.progress is not None:
                ingester.progress.resolution_completed()
            yield result

    ingestion = ingester.ingest(resolve())
    resolutions = tuple(resolutions_list)

    statuses: dict[RcpResolutionStatus, int] = {
        'AVAILABLE': 0, 'TEMPORARILY_UNAVAILABLE': 0, 'NOT_AVAILABLE': 0, 'NOT_APPLICABLE_HOMEOP': 0, 'UNRESOLVED': 0,
    }
    references = [reference for result in resolutions for reference in result.references]
    for result in resolutions:
        statuses[result.status] += 1
    languages = Counter(reference.language or 'unknown' for reference in references if reference.source == 'EMA')
    languages.setdefault('unknown', 0)
    downloaded = [outcome for outcome in ingestion.outcomes if not outcome.cache_hit]
    successful = [outcome for outcome in downloaded if outcome.acquisition.sha256 is not None]
    validated = ingestion.validated_documents
    acquired_hashes = {outcome.acquisition.sha256 for outcome in successful}
    population = set(selection.selected_cis)
    # Join associations, successful acquisitions and actual RAW rows in the catalog.
    # No availability is inferred solely from references or resolver status.
    inventory = tuple(item for item in catalog.inventory(snapshot_id=snapshot_id) if item.cis in population)
    stored_sizes = {item.sha256: item.raw_bytes for item in inventory}
    logical_inventory = tuple(item for item in catalog.logical_inventory(snapshot_id=snapshot_id)
                              if item.cis in population)
    validated_pairs = {(item.cis, item.raw_sha256) for item in logical_inventory}
    local_pairs = {(item.cis, item.sha256) for item in inventory}
    covered_this_run = {association.cis for outcome in successful for association in outcome.associations
                        if (association.cis, outcome.acquisition.sha256) in local_pairs}
    with_references = sum(bool(result.references) for result in resolutions)
    statistics = RcpBatchStatistics(
        total_cis_processed=len(resolutions),
        resolution_status_counts=statuses,
        cis_with_references=with_references,
        cis_without_references=len(resolutions) - with_references,
        total_rcp_references=len(references),
        bdpm_html_references=sum(r.source == 'BDPM' and r.document_type == 'HTML' for r in references),
        ema_pdf_references=sum(r.source == 'EMA' and r.document_type == 'PDF' for r in references),
        ema_language_distribution=dict(sorted(languages.items())),
        ingestion_attempts=len(downloaded),
        successful_acquisitions=len(successful),
        failed_acquisitions=len(ingestion.failures),
        cis_with_successful_acquisition_this_run=len(covered_this_run),
        unique_documents_acquired_this_run=len(acquired_hashes),
        references_sharing_request=len(references) - len(ingestion.outcomes),
        acquisitions_sharing_content=len(successful) - len(acquired_hashes),
        cis_with_local_rcp=len({item.cis for item in inventory}),
        unique_stored_documents=len(stored_sizes),
        total_raw_bytes=sum(stored_sizes.values()),
        unique_logical_documents_acquired_this_run=len({
            (item.acquisition.normalization_version, item.acquisition.normalized_sha256)
            for item in validated}),
        unique_stored_logical_documents=len({
            (item.normalization_version, item.normalized_sha256)
            for item in logical_inventory}),
        normalization_failures=len(ingestion.normalization_failures),
        cache=ingestion.cache,
        bdpm_http=ingestion.bdpm_http,
        ema_http=ingestion.ema_http,
        elapsed_seconds=max(0.0, monotonic() - started),
        http_200_responses=sum(item.acquisition.http_status == 200 for item in downloaded),
        validated_document_acquisitions=len(validated),
        cis_with_validated_local_rcp=len({item.cis for item in logical_inventory}),
        cis_raw_associations_without_validated_fingerprint=len(local_pairs - validated_pairs),
        direct_rcp_references=sum(r.relation_type == 'DIRECT' for r in references),
        indirect_rcp_references=sum(r.relation_type != 'DIRECT' for r in references),
        indirect_generic_references=sum(r.relation_type == 'GENERIC_REFERENCE' for r in references),
        indirect_imported_references=sum(r.relation_type == 'IMPORTED_MEDICINE_REFERENCE' for r in references),
    )
    return RcpBatchReport(snapshot_id, selection, statistics, resolutions, ingestion)
