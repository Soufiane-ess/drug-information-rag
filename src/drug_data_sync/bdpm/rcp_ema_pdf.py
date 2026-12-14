"""MEDIS-32 native PDF page views; no projection, OCR or medical admission.

Process-local lock isolates MuPDF diagnostics. Use processes for parallel reads.
Views follow native extraction order; this does not establish medical reading order.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
from importlib.metadata import version
from pathlib import Path
from threading import Lock
from typing import Iterator
import math

import pymupdf

from .rcp_ema_source import read_ema_source
from .rcp_normalization import validate_pdf

PDF_EXTRACTION_REVISION = 'ema-native-pages-v1'
_PDF_LOCK = Lock()


class PdfReadError(ValueError):
    """Technical error, with a manifest when emitted by open_ema_pdf."""
    manifest: dict | None = None


class PdfGlyphInventoryError(PdfReadError):
    """Immutable source does not match the approved MEDIS-23 inventory."""


PDF_GLYPH_POLICY = 'medis23-reviewed-ytracis-empty-p-v1'
# Professional decision relayed by the user on 2026-11-13 (MEDIS-23).
# The RAW hash deliberately bounds approval: no general P/font/zero-width filter.
_REVIEWED_EMPTY_P_RAW = '8123b33241b10dbfcb4629bb3467aa1429670b294228dd092db39f98319cf5ff'
_APPROVED_EMPTY_P_POSITIONS = frozenset({
    (2, 12), (2, 14), (2, 49), (2, 51), (2, 69), (2, 71),
    (3, 18), (3, 20), (3, 34), (3, 36), (3, 64), (3, 66),
    (4, 9), (4, 11), (4, 20), (4, 22), (4, 44), (4, 46),
    (5, 6), (5, 8), (5, 24), (5, 26), (5, 29), (5, 31),
    (5, 34), (5, 36), (5, 39), (5, 41), (5, 45), (5, 47),
    (5, 56), (5, 58), (5, 64), (5, 66), (5, 70), (5, 72),
    (5, 85), (5, 87), (5, 93), (5, 95), (6, 16), (6, 18),
    (7, 37), (7, 39), (7, 45), (7, 47), (7, 51), (7, 53),
    (8, 138), (8, 140), (13, 15), (13, 17), (13, 26), (13, 28),
    (15, 13), (15, 15), (17, 6), (17, 8), (17, 66), (17, 68),
    (18, 21), (18, 23), (19, 24), (19, 26), (19, 29), (19, 31),
})


def reviewed_empty_p(sha: str, span: dict, page: int, fragment: int) -> bool:
    """Require both the approved native position and the approved glyph properties."""
    if sha != _REVIEWED_EMPTY_P_RAW:
        return False
    chars = span['chars']
    candidate = (span['font'] == 'ZWAdobeF' and len(chars) == 1
                 and span['bbox'][0] == span['bbox'][2]
                 and chars[0]['c'] == 'P' and chars[0]['bbox'][0] == chars[0]['bbox'][2])
    approved = (page, fragment) in _APPROVED_EMPTY_P_POSITIONS
    if candidate != approved:
        raise PdfGlyphInventoryError(
            f'YTRACIS approved glyph inventory mismatch at page {page}, native fragment {fragment}: '
            f'approved={approved}, matching glyph={candidate}; no new exclusion authorized.')
    return approved


def validate_glyph_inventory(sha: str, pages: tuple[int, ...] | list[int],
                             positions: list[tuple[int, int]]) -> None:
    if sha != _REVIEWED_EMPTY_P_RAW:
        return
    expected = {p for p in _APPROVED_EMPTY_P_POSITIONS if p[0] in pages}
    actual = set(positions)
    if actual != expected or len(actual) != len(positions):
        raise PdfGlyphInventoryError(
            f'YTRACIS approved glyph inventory mismatch: missing={sorted(expected-actual)}, '
            f'unexpected={sorted(actual-expected)}, duplicates={len(positions)-len(actual)}.')


def excluded_glyph_record(page: int, fragment: int, span: dict) -> dict:
    return dict(page=page,fragment_index=fragment,text=''.join(c['c'] for c in span['chars']),
                font=span['font'],native_bbox=list(span['bbox']),
                evidence='MEDIS-23: professional decision relayed by user 2026-11-13; invisible P without business meaning.')



def locator(page: pymupdf.Page, sha: str, bbox, fragment: int | None = None) -> dict:
    """Keep unrotated native and displayed cropbox coordinates, never clip."""
    result = dict(raw_sha256=sha, page=(page.number or 0)+1,
        fragment_index=fragment, rotation=page.rotation,
        page_width=float(page.rect.width), page_height=float(page.rect.height),
        native_coordinate_system='pymupdf-unrotated-cropbox-points',
        native_bbox=list(bbox) if bbox is not None else None, bbox=None)
    if bbox is None or not all(math.isfinite(v) for v in bbox):
        result['bbox_unavailable_reason'] = 'Missing or non-finite native rectangle'
        return result
    native = pymupdf.Rect(bbox)
    displayed = native * page.rotation_matrix
    # Zero-width glyphs still retain their native coordinates and text.
    if native.is_empty or native.is_infinite or not page.rect.contains(displayed):
        result['bbox_unavailable_reason'] = 'Empty rectangle or outside displayed cropbox; not clipped'
    else:
        result['bbox'] = [float(displayed.x0), float(displayed.y0), float(displayed.x1), float(displayed.y1)]
    return result


def page_view(page: pymupdf.Page, sha: str) -> dict:
    data = page.get_text('rawdict', sort=False)
    if not isinstance(data, dict):
        raise PdfReadError('Native RAWDICT extraction returned no dictionary')
    fragments = []
    excluded = []
    index = 0
    for block_index, block in enumerate(data['blocks']):
        if block['type'] != 0:
            image = block.get('image')
            mask = block.get('mask')
            fragments.append(dict(kind='image' if block['type'] == 1 else 'unsupported',
                block_index=block_index, native_type=block['type'],
                locator=locator(page, sha, block.get('bbox'), index),
                image_sha256=hashlib.sha256(image).hexdigest() if image else None,
                mask_sha256=hashlib.sha256(mask).hexdigest() if mask else None,
                width=block.get('width'), height=block.get('height'),
                transform=block.get('transform')))
            index += 1
            continue
        for line_index, line in enumerate(block['lines']):
            for span in line['spans']:
                current = index
                index += 1  # Exclusion never renumbers retained native fragments.
                if reviewed_empty_p(sha, span, (page.number or 0)+1, current):
                    excluded.append(excluded_glyph_record((page.number or 0)+1, current, span))
                    continue
                fragments.append(dict(kind='text', block_index=block_index, line_index=line_index,
                    locator=locator(page, sha, span['bbox'], current),
                    text=''.join(c['c'] for c in span['chars']),
                    chars=span['chars'], font=span['font'], size=span['size'], flags=span['flags'],
                    script='superscript' if span['flags'] & 1 else 'normal',
                    direction=line['dir'], writing_mode=line['wmode']))
    return dict(page=(page.number or 0)+1, rotation=page.rotation,
        width=float(page.rect.width), height=float(page.rect.height),
        fragments=fragments, excluded_glyphs=excluded, native_fragment_count=index)


class EmaPdfReader:
    def __init__(self, pdf: pymupdf.Document, sha: str, manifest: dict):
        self.pdf = pdf
        self.sha = sha
        self.manifest = manifest
        self._consumed = False

    def __iter__(self) -> Iterator[dict]:
        if self._consumed:
            raise PdfReadError('Reader already consumed; open a new verified read')
        self._consumed = True
        for index in range(len(self.pdf)):
            view = page_view(self.pdf.load_page(index), self.sha)
            warning = pymupdf.TOOLS.mupdf_warnings(reset=True)
            if warning.strip():
                self.manifest['diagnostics'].append(dict(code='engine_warning',page=index+1,message=warning))
            if not view['fragments'] and not view['excluded_glyphs']:
                self.manifest['diagnostics'].append(dict(code='empty_native_page',page=index+1,
                    message='No native fragments; rendered content/OCR not assessed'))
            for fragment in view['fragments']:
                loc = fragment['locator']
                if 'bbox_unavailable_reason' in loc or fragment['kind'] == 'unsupported':
                    self.manifest['diagnostics'].append(dict(code='native_fragment_review',locator=loc,
                        message=loc.get('bbox_unavailable_reason', 'Unsupported native block type')))
            self.manifest['excluded_glyphs'].extend(view['excluded_glyphs'])
            self.manifest['processed_pages'] += 1
            yield view
        self.manifest['completed'] = True


@contextmanager
def open_ema_pdf(catalog_path: Path, raw_sha256: str) -> Iterator[EmaPdfReader]:
    """Verified streaming read. Exhaust iterator before claiming technical success.

    Retaining page views is optional caller behavior; no cache is written here.
    A partial/abandoned iterator remains incomplete. Warnings are not failures
    and success never establishes documentary or medical fidelity.
    """
    manifest: dict = dict(raw_sha256=raw_sha256, revision=PDF_EXTRACTION_REVISION,
        code_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        source_reader_sha256=hashlib.sha256(Path(__file__).with_name('rcp_ema_source.py').read_bytes()).hexdigest(),
        engine_version=version('pymupdf'), mupdf_version=pymupdf.mupdf_version,
        parameters=dict(sort=False, coordinate_box='crop', glyph_policy=PDF_GLYPH_POLICY),
        completed=False, processed_pages=0, status='incomplete',
        medical_fidelity='not_evaluated', diagnostics=[], excluded_glyphs=[])
    with _PDF_LOCK:
        pymupdf.TOOLS.mupdf_warnings(reset=True)
        try:
            raw, metadata = read_ema_source(catalog_path, raw_sha256)
            manifest.update(metadata)
            validate_pdf(raw)
            with pymupdf.open(stream=raw, filetype='pdf') as pdf:
                if pdf.needs_pass or not len(pdf):
                    raise PdfReadError('Encrypted or empty PDF; explicit handling required')
                manifest['total_pages'] = len(pdf)
                # This special 19-page RAW must match the complete approval
                # before ANY view is handed to the caller. No expanding filter.
                if raw_sha256 == _REVIEWED_EMPTY_P_RAW:
                    positions = []
                    for index in range(len(pdf)):
                        view = page_view(pdf.load_page(index), raw_sha256)
                        positions.extend((e['page'], e['fragment_index']) for e in view['excluded_glyphs'])
                    validate_glyph_inventory(raw_sha256, list(range(1, max(len(pdf), max(p for p, _ in _APPROVED_EMPTY_P_POSITIONS))+1)), positions)
                    manifest['approved_inventory_verified'] = True
                reader = EmaPdfReader(pdf, raw_sha256, manifest)
                yield reader
                manifest['status'] = ('warning' if manifest['diagnostics'] else 'technical_success') if manifest['completed'] else 'incomplete'
        except Exception as error:
            manifest['status'] = 'technical_failure'
            manifest['diagnostics'].append(dict(code='technical_failure',message=f'{type(error).__name__}: {error}'))
            failure = error if isinstance(error, PdfReadError) else PdfReadError(str(error))
            failure.manifest = manifest
            raise failure from (None if failure is error else error)
        finally:
            warning = pymupdf.TOOLS.mupdf_warnings(reset=True)
            if warning.strip():
                manifest['diagnostics'].append(dict(code='engine_warning',message=warning))
                if manifest['status'] == 'technical_success':
                    manifest['status'] = 'warning'
