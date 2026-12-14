"""Local EMA qualification only; no medical projection, admission or publication.

Half-open native-line ranges partition every page, including non-text/empty blocks.
Evidence is deliberately external to the medical JSON. Unknown remains unknown.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
import re

import pymupdf
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator

from .rcp_sections import Model, Section, MedicineStatus, folded

REVISION = 'ema-content-spans-v10'
Kind = Literal['rcp', 'notice', 'annex', 'other', 'undetermined']


class EmaDocument(Model):
    document_id: str = Field(pattern=r'^EMA-RCP-\d{8}$')
    cis: str = Field(pattern=r'^\d{8}$')
    document_type: Literal['RCP'] = 'RCP'
    source: Literal['EMA'] = 'EMA'
    source_url: str
    raw_path: str
    cis_associations: list[str]
    status_assertions: list[MedicineStatus] = Field(default_factory=list)
    sections: list[Section] = Field(default_factory=list)


    @model_validator(mode='after')
    def cis_identity(self) -> EmaDocument:
        if self.document_id != 'EMA-RCP-'+self.cis or self.cis not in self.cis_associations:
            raise ValueError('EMA document identity must match an associated catalogue CIS')
        return self


@dataclass(frozen=True)
class SourceLine:
    page: int  # 1-based PDF page, native extraction sequence within page
    native_line: int
    text: str
    bbox: tuple[float, float, float, float] | None = None


@dataclass(frozen=True)
class ContentSpan:
    kind: Kind
    start: int  # inclusive index in source_lines
    end: int  # exclusive
    evidence: tuple[str, ...]
    language: str | None = None
    fidelity: str = 'not_evaluated'


def native_cleaning(lines: list[SourceLine]) -> dict[int, tuple[str, str]]:
    """Keep the native inventory; return only auditable display replacements."""
    replacements = {}
    text_boxes: dict[int, list[tuple[float, float, float, float]]] = {}
    for line in lines:
        if line.bbox and any(c.isalpha() for c in line.text) and len(line.text.strip()) > 1:
            text_boxes.setdefault(line.page, []).append(line.bbox)
    for i, line in enumerate(lines):
        text = line.text
        prefix = re.match(r'[A-Za-z]{16,}(?=\d+[.)])', text)
        run = prefix[0] if prefix else text.strip()
        if (len(run) >= 16 and run.isalpha() and (prefix or not run.isupper()) and len(set(run)) <= 4
                and len({run[j:j+2] for j in range(len(run)-1)}) <= 6):
            replacements[i] = (text[len(run):] if prefix else '', 'repetitive_nonlexical_sequence')
            continue
        if len(text.strip()) == 1 and text.strip().isalpha():
            replacements[i] = ('', 'isolated_letter')
        elif text.strip() in {'-', '‐', '–', '—', '−'} and line.bbox:
            x0, y0, x1, y1 = line.bbox
            # A large overlay can span several rows. Ordinary list markers
            # sit beside their own row and have comparable height.
            rows = {round(top/4) for left, top, right, bottom in text_boxes.get(line.page, [])
                    if x0 < right and left < x1 and y0 < bottom and top < y1
                    and y1-y0 >= 3*(bottom-top)}
            if len(rows) >= 2:
                replacements[i] = ('', 'oversized_overlapping_dash')
    return replacements


def document_status(lines: list[SourceLine]) -> list[dict]:
    """Explicit source assertions only; no inference from an extraction error."""
    return [dict(source_index=i,page=l.page,text=l.text,value='no_longer_authorised')
            for i,l in enumerate(lines)
            if re.search(r"ce médicament n['’]est plus autorisé",l.text,re.I)]


def _annex_title(signature: str) -> bool:
    return re.fullmatch(r'annexe(?:[0-9]+|[ivxlcdm]+)?', signature) is not None


def _continues_sentence(lines: list[SourceLine], index: int, *, same_row: bool = False) -> bool:
    current = lines[index]
    previous = next((line for line in reversed(lines[max(0, index-3):index])
                     if line.text.strip()), None)
    if previous is None or previous.page != current.page or not previous.bbox or not current.bbox:
        return False
    if not previous.text.strip()[-1].isalpha():
        return False
    x0, y0, right, y1 = previous.bbox
    x, y, _, _ = current.bbox
    if same_row and abs(y-y0) <= 3 and -2 <= x-right <= (y1-y0)*1.5:
        return any(c.islower() for c in previous.text)
    if not (abs(x-x0) <= 14 and y0 < y <= y1 + (y1-y0)*.6):
        return False
    return (any(c.islower() for c in previous.text)
            and (current.text.strip().endswith('.') or current.text.lstrip()[:1].islower()
                 or re.search(r"\b(?:voir|cf|la|l['’])\s*$", previous.text, re.I) is not None))


def segment(lines: list[SourceLine], raw_sha256: str, *,
            external_annex_references: frozenset[int] = frozenset()) -> list[ContentSpan]:
    """Technical content ranges only, never document/CIS identities.

    Exact documentary titles prevent internal references from making boundaries.
    Repeated section 1 headings never create a new business or technical unit.
    """
    if not re.fullmatch('[a-f0-9]{64}', raw_sha256):
        raise ValueError('Invalid RAW SHA-256')
    if any((a.page, a.native_line) >= (b.page, b.native_line) for a, b in zip(lines, lines[1:])):
        raise ValueError('Source lines must have unique increasing native positions')
    cleaned = native_cleaning(lines)
    signatures = [folded(cleaned.get(i,(line.text,''))[0]) for i,line in enumerate(lines)]
    boundaries: dict[int, tuple[Kind, str]] = {0: ('undetermined', 'No explicit documentary heading')}
    for i, signature in enumerate(signatures):
        # A heading may be wrapped across adjacent native lines on one page.
        same_page = [s for j, s in enumerate(signatures[i:i+3], i) if lines[j].page == lines[i].page]
        combined = ''.join(same_page)
        kind: Kind | None = None
        reason = ''
        if _annex_title(signature):
            if i not in external_annex_references and not _continues_sentence(lines, i):
                kind, reason = 'annex', 'Explicit annex heading'
        elif signature in ('notice', 'bnotice', 'noticeinformationdelutilisateur', 'noticeinformationdupatient'):
            if signature != 'notice' or not _continues_sentence(lines, i):
                kind, reason = 'notice', 'Explicit patient leaflet heading'
        elif signature in ('noticeinformationde', 'noticeinformation') and combined.startswith(('noticeinformationdelutilisateur','noticeinformationdupatient')):
            kind, reason = 'notice', 'Explicit patient leaflet heading'
        elif (signature == 'resumedescaracteristiquesduproduit'
              or signature in ('resumedescaracteristiques', 'resumedes')
              and any(''.join(same_page[:n]) == 'resumedescaracteristiquesduproduit' for n in (2,3))):
            count = next(n for n in (1,2,3) if ''.join(same_page[:n]) == 'resumedescaracteristiquesduproduit')
            following = next((line for line in lines[i+count:] if line.text.strip()),None)
            last = lines[i+count-1]
            # A title wrapped inside a sentence/cell continues on the next line
            # in the same column. Its exact prefix alone is not a boundary.
            continuation = (following is not None and following.page == last.page
                and last.bbox is not None and following.bbox is not None
                and abs(last.bbox[0]-following.bbox[0]) < 12
                and -2 <= following.bbox[1]-last.bbox[3] < (last.bbox[3]-last.bbox[1])*1.5
                and following.text.lstrip()[:1].islower())
            if not continuation and not _continues_sentence(lines, i, same_row=True):
                kind, reason = 'rcp', 'Explicit summary of product characteristics heading'
        elif signature.startswith('aetiquetage') or signature == 'etiquetage':
            kind, reason = 'other', 'Explicit labelling heading'
        if kind is not None:
            boundaries[i] = (kind, reason)
    starts = sorted(boundaries)
    spans = []
    for i, start in enumerate(starts):
        end = starts[i+1] if i+1 < len(starts) else len(lines)
        if start == end:
            continue
        kind, reason = boundaries[start]
        spans.append(ContentSpan(kind, start, end,
                          (reason,), 'fr' if kind in ('rcp', 'notice') else None))
    return spans


def qualify_catalog(catalog_path: Path, raw_sha256: str) -> dict:
    """Return an audit sidecar. Catalogue opened read-only; RAW hash checked by API.

    MEDIS-32 supplies native views, diagnostics and the bounded glyph policy.
    No RAWDICT cache is required; this qualification sidecar retains only lines.
    """
    from .rcp_ema_pdf import open_ema_pdf

    lines = []
    external_annex_references: set[int] = set()
    with open_ema_pdf(catalog_path, raw_sha256) as reader:
        for view in reader:
            page = reader.pdf[view['page'] - 1]
            external_links = [link['from'] for link in page.get_links()
                              if link['kind'] == pymupdf.LINK_URI
                              and re.match(r'https?://', link.get('uri', ''), re.I)]
            grouped: dict[tuple[int, int], list[dict]] = {}
            for fragment in view['fragments']:
                key = (fragment['block_index'], fragment.get('line_index', -1))
                grouped.setdefault(key, []).append(fragment)
            for index, fragments in enumerate(grouped.values()):
                boxes = [f['locator']['native_bbox'] for f in fragments if f['locator']['native_bbox']]
                bbox = (min(b[0] for b in boxes), min(b[1] for b in boxes),
                        max(b[2] for b in boxes), max(b[3] for b in boxes)) if boxes else None
                text = ''.join(f.get('text', '') for f in fragments)
                if bbox and external_links and _annex_title(folded(text)):
                    box = pymupdf.Rect(bbox) * page.rotation_matrix
                    centre = (box.tl + box.br) / 2
                    if any(link.contains(centre) for link in external_links):
                        external_annex_references.add(len(lines))
                lines.append(SourceLine(view['page'], index, text, bbox))
            if not grouped:
                lines.append(SourceLine(view['page'], 0, ''))
    manifest = reader.manifest
    metadata = {key: manifest[key] for key in ('acquisitions', 'associations', 'source_statuses')}
    pages = manifest['total_pages']
    spans = segment(lines, raw_sha256, external_annex_references=frozenset(external_annex_references))
    return dict(revision=REVISION, raw_sha256=raw_sha256,
        raw_path=f'{catalog_path.resolve().as_uri().replace("file:", "sqlite:")}#sha256={raw_sha256}',
        engine_version=manifest['engine_version'], pages=pages, **metadata,
        primitive_manifest=manifest,
        external_annex_reference_indices=sorted(external_annex_references),
        document_status=document_status(lines),
        source_cleaning={str(i):dict(text=text,policy=policy) for i,(text,policy) in native_cleaning(lines).items()},
        source_lines=[asdict(line) for line in lines], spans=[asdict(unit) for unit in spans],
        diagnostics=[dict(code='qualification_review_required', blocking=False,
            message='Documentary context/coverage require review; CIS identity comes only from catalogue, no admission'),
            *[dict(code='unqualified_segment', span_index=i, blocking=False)
              for i,u in enumerate(spans) if u.kind == 'undetermined']])


def catalogue_documents(qualification: dict) -> list[dict]:
    """Only existing CIS/acquisition links determine document identities/URLs."""
    associations = qualification['associations']
    records = []
    for cis in sorted({a['cis'] for a in associations}):
        if not re.fullmatch(r'\d{8}', cis):
            raise ValueError('Invalid catalogue CIS')
        owners = {a['acquisition_id'] for a in associations if a['cis'] == cis}
        urls = sorted({a['source_url'] for a in qualification['acquisitions'] if a['id'] in owners})
        if not urls:
            raise ValueError('CIS association has no matching acquisition URL')
        # Identical RAW may have several acquisition URLs. All remain in the
        # sidecar; this deterministic display URL never selects different bytes.
        records.append(dict(cis=cis, document_id='EMA-RCP-'+cis, source_url=urls[0]))
    return records


def status_assertions(qualification: dict, cis: str) -> list[MedicineStatus]:
    assertions=[MedicineStatus(cis=s['cis'],snapshot_id=s['snapshot_id'],source='bdpm_cis_raw',
        context=key,value=s[key]) for s in qualification['source_statuses'] if s['cis']==cis
        for key in ('authorization_status','commercialization_status','availability_status')]
    if qualification.get('document_status'):
        assertions.append(MedicineStatus(cis=cis,snapshot_id=qualification['raw_sha256'],source='ema_pdf',
            context='authorization_status',value='Ce médicament n’est plus autorisé'))
    return assertions
