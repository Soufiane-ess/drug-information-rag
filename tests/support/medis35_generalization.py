"""Deterministic, read-only selection of 20 new EMA RAW for MEDIS-35.

Size quartiles provide breadth; historical page/figure counts and CIS sharing
enrich each stratum. Selection is purposive, not a prevalence estimate.
No extraction or acquisition occurs here.
"""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlsplit

from drug_data_sync.bdpm.rcp_section_workflow import atomic_write, digest, json_bytes


def select(catalog: Path, previous: Path, output: Path) -> dict:
    excluded = {r['raw_sha256'] for r in json.loads(previous.read_text())['documents']}
    with closing(sqlite3.connect(catalog.resolve().as_uri()+'?mode=ro', uri=True)) as db:
        rows = db.execute('''SELECT r.sha256,min(r.source_url),count(DISTINCT a.cis)
            FROM bdpm_rcp_acquisition r JOIN bdpm_rcp_association a ON a.acquisition_id=r.id
            WHERE a.source='EMA' AND r.sha256 IS NOT NULL GROUP BY r.sha256 ORDER BY r.sha256''').fetchall()
        sizes = dict(db.execute('SELECT sha256,length(content) FROM bdpm_rcp_document_raw'))
    population = []
    for sha, url, sharing in rows:
        checkpoint = catalog.parent/'results'/(sha+'.json')
        state = json.loads(checkpoint.read_text())
        parameters = next(t['parameters'] for t in state['tool_statuses'] if t['name']=='PyMuPDF RAWDICT')
        name = urlsplit(url).path.rsplit('/', 1)[-1].removesuffix('-epar-product-information_fr.pdf')
        name = re.sub('[^a-z0-9-]', '-', name.lower()).strip('-')
        population.append(dict(name=name, raw_sha256=sha, raw_bytes=sizes[sha],
            pages=parameters['total_pages'], historical_figures=state.get('block_kinds', {}).get('figure', 0),
            cis_count=sharing, source_url=url, checkpoint_sha256=digest(checkpoint)))
    old_names = {r['name'] for r in population if r['raw_sha256'] in excluded}
    eligible = sorted((r for r in population if r['raw_sha256'] not in excluded and r['name'] not in old_names),
                      key=lambda r: (r['raw_bytes'],r['raw_sha256']))
    chosen = []
    used_names = set()
    for quartile in range(4):
        stratum = eligible[len(eligible)*quartile//4:len(eligible)*(quartile+1)//4]
        criteria = [('long', lambda r: (-r['pages'],r['raw_sha256'])),
                    ('illustrated', lambda r: (-r['historical_figures'],r['raw_sha256'])),
                    ('shared', lambda r: (-r['cis_count'],r['raw_sha256'])),
                    ('typical', lambda r: (abs(r['raw_bytes']-stratum[len(stratum)//2]['raw_bytes']),r['raw_sha256'])),
                    ('short', lambda r: (r['pages'],r['raw_sha256']))]
        for label, key in criteria:
            record = next(r for r in sorted(stratum,key=key) if r['name'] not in used_names).copy()
            used_names.add(record['name'])
            record.update(reason=f'Q{quartile+1} by RAW size; {label}', inspect=[1])
            chosen.append(record)
    result = dict(selection='20 new EMA RAW: five distinct medicine names per size quartile; '
                  'long/illustrated/shared/typical/short; historical metrics only, no manual table reviews.',
                  previous_sample_sha256=digest(previous), excluded_sha256=sorted(excluded),
                  population_count=len(population), eligible_count=len(eligible), documents=chosen)
    atomic_write(output,json_bytes(result),immutable=True)
    return result
