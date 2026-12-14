"""Bounded, read-only MEDIS-35 comparison. No migration or admission mechanism."""
from __future__ import annotations

from collections import Counter
import json
from pathlib import Path
import re
import subprocess
import time
import unicodedata
import xml.etree.ElementTree as ET

import psutil

from drug_data_sync.bdpm.rcp_ema_pdf import open_ema_pdf
from drug_data_sync.bdpm.rcp_ema_sections import script_text, section_heading
from drug_data_sync.bdpm.rcp_section_workflow import digest

REVISION = 'medis35-cis-full-pdf-audit-v3'


def tokens(text: str) -> list[str]:
    # Typography only; do not remove negations, numbers, units or conditions.
    text = unicodedata.normalize('NFKC', text).replace('’', "'")
    return re.findall(r"\w+|[^\w\s]", text, re.UNICODE)


def literal(text: str, expected: str) -> bool:
    source, target = tokens(text), tokens(expected)
    return bool(target) and any(source[i:i+len(target)] == target for i in range(len(source)-len(target)+1))


def difference(source: str, candidate: str) -> dict:
    expected, actual = Counter(tokens(source)), Counter(tokens(candidate))
    missing, extra = expected-actual, actual-expected
    return dict(source_tokens=expected.total(), candidate_tokens=actual.total(),
        missing_tokens=missing.total(), extra_tokens=extra.total(),
        missing=dict(missing), extra=dict(extra),
        status='review_required' if missing or extra else 'token_counts_equal_not_fidelity')


def sample_records(path: Path) -> list[dict]:
    records = json.loads(path.read_text())['documents']
    if not 1 <= len(records) <= 20:
        raise ValueError('Bounded sample required (1–20 RAW); no full-corpus mode')
    if len({r['raw_sha256'] for r in records}) != len(records):
        raise ValueError('Duplicate RAW in sample')
    for r in records:
        if not re.fullmatch('[a-f0-9]{64}', r['raw_sha256']) or not re.fullmatch('[a-z0-9-]+', r['name']):
            raise ValueError('Invalid sample identifier')
    return records


def measured(command: list[str], output: Path, timeout: float = 600) -> dict:
    """RSS sum sampled across harness, command and descendants; not sum of peaks."""
    started = time.monotonic(); peak = 0; outcome = 'completed'
    with output.open('xb') as stdout, output.with_suffix(output.suffix+'.stderr').open('xb') as stderr:
        child = subprocess.Popen(command, stdout=stdout, stderr=stderr, start_new_session=True)
        try:
            while child.poll() is None:
                processes = [psutil.Process(), psutil.Process(child.pid)]
                try: processes.extend(psutil.Process(child.pid).children(recursive=True))
                except psutil.NoSuchProcess: pass
                rss = 0
                for process in {p.pid: p for p in processes}.values():
                    try: rss += process.memory_info().rss
                    except psutil.NoSuchProcess: pass
                peak = max(peak, rss)
                if time.monotonic()-started > timeout:
                    outcome = 'timeout'
                    break
                time.sleep(.1)
        finally:
            if child.poll() is None:
                # Kill the isolated benchmark command tree, never other workers.
                import os
                import signal
                os.killpg(child.pid, signal.SIGKILL)
            child.wait()
    return dict(seconds=time.monotonic()-started, peak_tree_rss_bytes=peak,
        rss_sampling_seconds=.1, returncode=child.returncode, outcome=outcome,
        stderr_sha256=digest(output.with_suffix(output.suffix+'.stderr')),
        stderr_bytes=output.with_suffix(output.suffix+'.stderr').stat().st_size)


def poppler_pages(path: Path) -> list[dict]:
    root = ET.parse(path).getroot()
    return [dict(width=float(p.attrib['width']), height=float(p.attrib['height']),
        words=[dict(text=w.text or '', bbox=[float(w.attrib[k]) for k in ('xMin','yMin','xMax','yMax')])
               for w in p.findall('.//{*}word')]) for p in root.findall('.//{*}page')]


def projected_text(document: dict) -> str:
    return ' '.join(' '.join([s['number'] or '', s['title'],
        *[c.get('text','') for c in s['content']]]) for s in document['sections'])


def projection_audit(artifact: dict) -> list[dict]:
    """Residual native text is flagged, never silently declared covered by an image."""
    q = artifact['manifest']['qualification']; results = []
    for document in artifact['documents']:
        d = document.model_dump(mode='json')
        source = q['source_lines']  # Full PDF shared by associated CIS, no scope invention.
        retained = projected_text(d)
        png_paths = {c['image_path'] for s in d['sections'] for c in s['content'] if c['type']=='table_image'}
        captures = [c for c in artifact['captures'] if c['image_path'] in png_paths]
        # Geometric native accounting is a diagnostic only. Captures are also
        # compared independently to Poppler renders; no blanket coverage waiver.
        image_text = []
        exclusions={}
        for issue in artifact['diagnostics']:
            if issue['code'] not in {'page_number_excluded','figure_content_excluded','withdrawn_ambiguous_content_excluded'}:
                continue
            index=issue.get('source_index')
            if (type(index) is not int or not 0<=index<len(source) or issue.get('blocking') is not False
                    or issue.get('raw_sha256')!=q.get('raw_sha256')
                    or issue.get('text')!=source[index]['text']
                    or issue.get('page')!=source[index]['page']
                    or issue.get('native_bbox')!=list(source[index].get('bbox') or ())):
                raise ValueError('Invalid page-number exclusion trace')
            if index in exclusions:
                raise ValueError('Duplicate page-number exclusion trace')
            exclusions[index]=issue['text']
        normalized={}
        for issue in artifact['diagnostics']:
            if issue['code']!='native_text_cleaned':continue
            index=issue.get('source_index')
            expected=q.get('source_cleaning',{}).get(str(index))
            if (type(index) is not int or not 0<=index<len(source) or not expected
                    or issue.get('blocking') is not False or issue.get('raw_sha256')!=q['raw_sha256']
                    or issue.get('text')!=source[index]['text'] or issue.get('page')!=source[index]['page']
                    or issue.get('native_bbox')!=list(source[index].get('bbox') or ())
                    or issue.get('normalized_text')!=expected['text'] or issue.get('policy')!=expected['policy']):
                raise ValueError('Invalid native cleaning trace')
            if index in normalized:raise ValueError('Duplicate native cleaning trace')
            normalized[index]=expected['text']
        for issue in artifact['diagnostics']:
            if issue['code'] not in {'typography_normalized','heading_punctuation_normalized'}:continue
            index=issue.get('source_index')
            if (type(index) is not int or not 0<=index<len(source) or issue.get('blocking') is not False
                    or issue.get('text')!=source[index]['text']
                    or issue.get('page')!=source[index]['page']
                    or issue.get('native_bbox')!=list(source[index].get('bbox') or ())):
                raise ValueError('Invalid structural/typography normalization trace')
            before=normalized.get(index,source[index]['text'])
            if issue['code']=='typography_normalized':
                fragments=issue.get('fragments',[])
                if index in normalized or ''.join(f['text'] for f in fragments)!=before:
                    raise ValueError('Invalid typography fragments')
                expected=''.join(script_text(f) for f in fragments)
            else:
                nearby=[]
                for j in range(index,len(source)):
                    if source[j]['page']!=issue['page']:break
                    value=normalized.get(j,source[j]['text'])
                    if value.strip():nearby.append(dict(kind='line',text=value,page=issue['page']))
                    if len(nearby)==3:break
                heading=section_heading(nearby,0) if nearby else None
                marker=re.match(r'^\s*'+re.escape(heading[0])+r'([.)])',before) if heading else None
                if not marker or issue.get('input_text')!=before:
                    raise ValueError('Invalid heading punctuation normalization')
                expected=before[:marker.start(1)]+before[marker.end(1):]
            if issue.get('normalized_text')!=expected:
                raise ValueError('Invalid normalization result')
            normalized[index]=expected
        for index,line in enumerate(source):
            if index in exclusions:continue
            bbox = line.get('bbox')
            if bbox and any(c['page']==line['page'] and c['bbox'][0] <= bbox[0] and c['bbox'][1] <= bbox[1]
                and c['bbox'][2] >= bbox[2] and c['bbox'][3] >= bbox[3] for c in captures):
                image_text.append(line['text'])
        # Exclusions are separately accounted, never treated as medical content.
        diff = difference(' '.join(normalized.get(index,l['text']) for index,l in enumerate(source) if index not in exclusions), retained+' '+' '.join(image_text))
        results.append(dict(unit_id=document.document_id, **diff,
            traced_page_number_exclusions=sum(i['code']=='page_number_excluded' for i in artifact['diagnostics']),
            traced_figure_content_exclusions=sum(i['code']=='figure_content_excluded' for i in artifact['diagnostics']),
            traced_normalizations=len(normalized),
            image_accounting='native_bbox_containment_only_not_completeness',
            source_order='native_only_not_certified', medical_fidelity='not_certified', admission='not_admitted'))
    return results


def capture_padding_findings(artifact: dict, catalog: Path) -> list[dict]:
    """Explain aggregate boxes enlarged by blank spans; never waive fidelity checks."""
    q=artifact['manifest']['qualification']; findings=[]
    source={(l['page'],l['native_line']):(i,l) for i,l in enumerate(q['source_lines'])}
    with open_ema_pdf(catalog,q['raw_sha256']) as reader:
        for view in reader:
            groups={}
            for f in view['fragments']:
                groups.setdefault((f['block_index'],f.get('line_index',-1)),[]).append(f)
            for native_line,fragments in enumerate(groups.values()):
                index,line=source[(view['page'],native_line)]
                if ''.join(f.get('text','') for f in fragments)!=line['text']:
                    raise ValueError('Native source differs during padding investigation')
                boxes=[f['locator']['bbox'] or f['locator']['native_bbox'] for f in fragments
                       if f['kind']!='text' or f['text'].strip()]
                if not boxes:continue
                visible=[min(b[0] for b in boxes),min(b[1] for b in boxes),
                         max(b[2] for b in boxes),max(b[3] for b in boxes)]
                def contains(outer,inner):
                    return outer[0]<=inner[0] and outer[1]<=inner[1] and outer[2]>=inner[2] and outer[3]>=inner[3]
                for capture in artifact['captures']:
                    if (capture['page']==view['page'] and contains(capture['bbox'],visible)
                            and line.get('bbox') and not contains(capture['bbox'],line['bbox'])):
                        findings.append(dict(source_index=index,page=view['page'],text=line['text'],
                            native_bbox=line['bbox'],visible_bbox=visible,image_path=capture['image_path'],
                            conclusion='visible_fragments_inside_png_blank_span_extends_aggregate_bbox',
                            medical_fidelity='not_certified'))
                        break
    return findings


def historical(workspace: Path, sha: str) -> dict:
    checkpoint = workspace/'results'/(sha+'.json')
    data = json.loads(checkpoint.read_text()); expected = data['artifact_sha256']
    path = workspace/'artifacts'/(expected+'.json')
    if digest(path) != expected: raise ValueError('Historical artifact SHA mismatch: '+sha)
    value = json.loads(path.read_text())
    return dict(checkpoint_sha256=digest(checkpoint), artifact_sha256=expected,
        artifact_bytes=path.stat().st_size, blocks=data.get('blocks'),
        historical_checks_passed=data.get('checks_passed'),
        unit_kinds=dict(Counter(u['kind'] for u in value['units'])),
        # Paths retained locally for before/after checks, not altered.
        checkpoint_path=str(checkpoint), artifact_path=str(path))


def catalogue_projection_checks(artifact: dict) -> dict[str,bool]:
    """Checks against catalogue evidence, not medical scope inference."""
    q=artifact['manifest']['qualification']; documents=artifact['documents']
    expected=sorted({a['cis'] for a in q['associations']})
    urls={cis:{a['source_url'] for a in q['acquisitions'] if a['id'] in {
        link['acquisition_id'] for link in q['associations'] if link['cis']==cis}} for cis in expected}
    notice_expected=any(s['kind']=='notice' for s in q['spans'])
    return dict(catalogue_cis_inventory=[d.cis for d in documents]==expected,
        business_ids_from_cis=all(d.document_id=='EMA-RCP-'+d.cis for d in documents),
        source_urls_associated_to_cis=all(d.source_url in urls.get(d.cis,set()) for d in documents),
        shared_pdf_sections_equal=bool(documents) and all(d.sections==documents[0].sections for d in documents),
        notice_context_retained=not notice_expected or bool(documents) and all(
            any(s.number is None and s.title=='Notice' and s.content for s in d.sections) for d in documents))


def internal_reference_checks(artifact: dict, name: str) -> dict[str,bool]:
    pages={'ytracis':(4,),'kivexa':(5,),'tysabri':(9,32)}.get(name,())
    q=artifact['manifest']['qualification']; starts={s['start'] for s in q['spans']}
    text=projected_text(artifact['documents'][0].model_dump(mode='json')) if artifact['documents'] else ''
    probes={}
    for page in pages:
        refs=[]
        for index,line in enumerate(q['source_lines']):
            folded=''.join(c for c in unicodedata.normalize('NFKD',line['text']).casefold() if not unicodedata.combining(c))
            if line['page']==page and 'resume des caracteristiques du produit' in folded and folded.strip()!='resume des caracteristiques du produit':
                refs.append((index,line['text']))
        probes[f'internal_reference_p{page}_retained_without_boundary']=bool(refs) and all(
            index not in starts and literal(text,line) for index,line in refs)
    return probes
