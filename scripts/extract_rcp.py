"""Local RCP extraction: EMA workflow and offline HTML/EMA corpus orchestration."""
import argparse
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from contextlib import closing
import hashlib
from importlib.metadata import version
import json
from multiprocessing import get_context
from pathlib import Path
import sqlite3
import sys
import time
from uuid import uuid4

from drug_data_sync.bdpm.rcp_ema_sections import review_from_dict
from drug_data_sync.bdpm.rcp_ema_workflow import EmaSectionStore
from drug_data_sync.bdpm.rcp_catalog import RcpDocumentCatalog
from drug_data_sync.bdpm import rcp_section_workflow
from drug_data_sync.bdpm.rcp_section_workflow import (
    SectionStore, atomic_write, digest, json_bytes, source_context, workspace_lock,
)


def html_inventory(catalog: Path) -> list[dict]:
    with closing(sqlite3.connect(catalog.resolve().as_uri()+'?mode=ro', uri=True)) as db:
        return [dict(raw_sha256=sha, cis=cis) for sha, cis in db.execute('''
            SELECT DISTINCT r.sha256,a.cis FROM bdpm_rcp_acquisition r
            JOIN bdpm_rcp_association a ON a.acquisition_id=r.id
            WHERE a.source='BDPM' AND a.document_type='HTML' AND r.sha256 IS NOT NULL
            ORDER BY r.sha256,a.cis''')]


def html_process(catalog_path: Path, root: Path, record: dict, captures: int) -> dict:
    """Reuse intact completed batch outputs; keep each CIS/RAW version isolated."""
    sha, cis = record['raw_sha256'], record['cis']
    folder = root/'html'/sha/cis
    receipt_path = folder/'batch-receipt.json'
    # Separate from SectionStore's lock, which spans the actual extraction.
    with workspace_lock(folder/'batch-control'):
        catalog = RcpDocumentCatalog(catalog_path)
        catalog.read(sha)  # Existing SHA verification, even on resume.
        url, statuses, provenance = source_context(catalog, sha, cis)
        context = dict(catalog=str(catalog_path.resolve()), raw_sha256=sha, cis=cis,
                       url=url, statuses=[s.model_dump(mode='json') for s in statuses], provenance=provenance,
                       python=sys.version, dependencies={name: version(name) for name in
                           ('playwright', 'beautifulsoup4', 'pydantic', 'Pillow')},
                       code={p.name: digest(p) for p in
                           sorted(Path(rcp_section_workflow.__file__).parent.glob('*.py'))},
                       runner_sha256=digest(Path(__file__)))
        fingerprint = hashlib.sha256(json_bytes(context)).hexdigest()
        if receipt_path.exists():
            receipt = json.loads(receipt_path.read_text())
            if receipt['fingerprint'] != fingerprint:
                raise ValueError('HTML checkpoint incompatible; choose a new workspace')
            for name, expected in receipt['files'].items():
                path = folder/name
                if not path.resolve().is_relative_to(folder.resolve()) or digest(path) != expected:
                    raise ValueError(f'HTML output integrity mismatch: {name}')
            if set(receipt['files']) != {str(p.relative_to(folder)) for p in
                    (folder/'extractions').rglob('*') if p.is_file()}:
                raise ValueError('HTML workspace files changed; review outputs before resuming')
            return receipt['result'] | {'reused': True}
        try:
            result = dict(phase='completed', results=[SectionStore(folder/'extractions').process(
                catalog, sha, cis, max_workers=captures)])
        except Exception as exc:
            result = dict(phase='execution_error', error=f'{type(exc).__name__}: {exc}')
        files = {str(p.relative_to(folder)): digest(p) for p in
                 sorted((folder/'extractions').rglob('*')) if p.is_file()}
        atomic_write(receipt_path, json_bytes(dict(fingerprint=fingerprint, context=context,
                     files=files, result=result)), immutable=True)
        return result | {'reused': False}


def ema_inventory(catalog: Path) -> list[str]:
    """One extraction per shared RAW, using catalogue associations read-only."""
    with closing(sqlite3.connect(catalog.resolve().as_uri()+'?mode=ro', uri=True)) as db:
        return [row[0] for row in db.execute('''SELECT DISTINCT r.sha256
            FROM bdpm_rcp_acquisition r JOIN bdpm_rcp_association a
            ON a.acquisition_id=r.id WHERE a.source='EMA' AND r.sha256 IS NOT NULL
            ORDER BY r.sha256''')]


def batch_task(catalog: Path, output: Path, record: dict, captures: int,
               ema_root: Path, ema_options: dict) -> dict:
    """Process one RAW PDF or one HTML RAW/CIS pair in its own workspace."""
    try:
        if record['source'] == 'html':
            return html_process(catalog, output, record, captures)
        sha = record['raw_sha256']
        state = EmaSectionStore(ema_root/sha).process(catalog, sha, **ema_options)
        return dict(phase=state['phase'],
                    retry_limit_reached=state.get('retry_limit_reached', False),
                    attempts=len(state['attempts']),
                    extraction_attempts=state['attempts'],
                    quality_attempts=state.get('quality_attempts', []),
                    results=state.get('results', []))
    except Exception as exc:
        return dict(phase='execution_error', error=f'{type(exc).__name__}: {exc}')


def batch_results(records, catalog: Path, output: Path, captures: int,
                  workers: int, ema_root: Path, ema_options: dict):
    if workers == 1:
        for index, record in records:
            yield index, record, batch_task(catalog, output, record, captures, ema_root, ema_options)
        return
    # Spawn gives each document interpreter its own Playwright event loop and
    # SQLite connections. At most `workers` jobs are submitted at any instant.
    pool = ProcessPoolExecutor(max_workers=workers, mp_context=get_context('spawn'))
    pending = {}
    remaining = iter(records)

    def submit_next():
        item = next(remaining, None)
        if item is not None:
            index, record = item
            pending[pool.submit(batch_task, catalog, output, record, captures, ema_root, ema_options)] = (index, record)

    try:
        for _ in range(workers):
            submit_next()
        while pending:
            ready, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in ready:
                index, record = pending.pop(future)
                yield index, record, future.result()
                submit_next()
    finally:
        for future in pending:
            future.cancel()
        pool.shutdown(wait=True, cancel_futures=True)


def batch(args) -> dict:
    source = getattr(args, 'source', 'ema')
    from itertools import zip_longest

    ema = [dict(raw_sha256=sha, source='ema') for sha in ema_inventory(args.catalog)] if source in ('ema', 'all') else []
    html = [r | {'source': 'html'} for r in html_inventory(args.catalog)] if source in ('html', 'all') else []
    inventory = [record for pair in zip_longest(ema, html) for record in pair if record is not None]
    ema_root = args.output if source == 'ema' else args.output/'ema'
    if ema and (ema_root/'.ema-state').exists():
        raise ValueError('Legacy shared EMA workspace; choose a new output directory for this batch')
    report_path = args.output/'batch-reports'/(uuid4().hex+'.json')
    details = report_path.with_suffix('')
    atomic_write(details/'inventory.json', json_bytes(inventory), immutable=True)
    report: dict = dict(catalog=str(args.catalog.resolve()), inventory=inventory,
                  details_directory=str(details),
                  total=len(inventory), processed=0, interrupted=False, results=[])
    started = time.monotonic()
    workers = getattr(args, 'workers', 3)
    report['workers'] = workers

    def save(*, final=False):
        report['duration_seconds'] = time.monotonic()-started
        report['phases'] = dict(Counter(r['phase'] for r in report['results']))
        report['remaining'] = len(inventory)-report['processed']
        # Keep progress writes small even for 14k documents. Detailed records
        # are durable independently; the final report consolidates them.
        snapshot = report if final else {k: v for k, v in report.items() if k not in ('inventory','results')}
        atomic_write(report_path, json_bytes(snapshot))

    save()
    print(f'{len(inventory)} travaux RCP locaux ; bilan : {report_path}', file=sys.stderr, flush=True)

    def record_result(index: int, record: dict, result: dict):
        result.update(record)
        atomic_write(details/f'{index:06d}.json', json_bytes(result), immutable=True)
        report['results'].append(result)
        report['processed'] += 1
        save()
        print(f"[{report['processed']}/{len(inventory)}] {record['source']} "
              f"{record['raw_sha256']} {result['phase']}", file=sys.stderr, flush=True)

    try:
        jobs = batch_results(list(enumerate(inventory, 1)), args.catalog, args.output,
                             getattr(args, 'captures', 1), workers, ema_root,
                             dict(retry_transient=args.retry_transient,
                                  max_attempts=args.max_attempts, timeout=args.timeout))
        try:
            for index, record, result in jobs:
                record_result(index, record, result)
        finally:
            jobs.close()
    except KeyboardInterrupt:
        report['interrupted'] = True
        raise
    finally:
        save(final=True)
        print(f'Bilan : {report_path}', file=sys.stderr, flush=True)
    return report


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True)
    commands=parser.add_subparsers(dest='command',required=True)
    extract=commands.add_parser('extract')
    extract.add_argument('--catalog',type=Path,required=True)
    extract.add_argument('--sha256',required=True)
    extract.add_argument('--review',type=Path)
    extract.add_argument('--retry-transient',action='store_true')
    extract.add_argument('--max-attempts',type=int,default=3)
    extract.add_argument('--timeout',type=float,default=600)
    corpus=commands.add_parser('batch', help='Process local EMA PDFs, BDPM HTML, or both')
    corpus.add_argument('--catalog',type=Path,required=True)
    corpus.add_argument('--source',choices=('ema','html','all'),default='ema')
    corpus.add_argument('--captures',type=int,choices=(1,2),default=1,
                        help='Concurrent table captures per HTML document (default: 1)')
    corpus.add_argument('--workers',type=int,choices=(1,2,3),default=3,
                        help='Shared document workers for EMA and HTML (default: 3)')
    corpus.add_argument('--retry-transient',action='store_true')
    corpus.add_argument('--max-attempts',type=int,default=3)
    corpus.add_argument('--timeout',type=float,default=600)
    check=commands.add_parser('revalidate')
    check.add_argument('--sha256',required=True)
    args=parser.parse_args()
    if args.command == 'batch':
        import math
        if args.max_attempts < 1 or not math.isfinite(args.timeout) or args.timeout <= 0:
            parser.error('Positive finite timeout and positive max-attempts required')
        result = batch(args)
        print(json.dumps(result,ensure_ascii=False,indent=2))
        if any(r['phase'] != 'completed' for r in result['results']):
            raise SystemExit(1)
        return
    store=EmaSectionStore(args.output)
    if args.command=='revalidate':
        result=store.revalidate(args.sha256)
    else:
        review=None
        if args.review:
            data=json.loads(args.review.read_text())
            review = review_from_dict(data)
        result=store.process(args.catalog,args.sha256,review=review,retry_transient=args.retry_transient,
                             max_attempts=args.max_attempts,timeout=args.timeout)
    print(json.dumps(result,ensure_ascii=False,indent=2))
    if result['phase'] in ('deterministic_error','transient_error','artifact_error'):
        raise SystemExit(1)


if __name__=='__main__':main()
