"""Pure logical identity of BDPM RCP/leaflet HTML; RAW bytes remain untouched."""

import hashlib
import re
import unicodedata

from bs4 import BeautifulSoup, Comment, Tag
from bs4.dammit import EncodingDetector


BDPM_HTML_NORMALIZATION_VERSION = 'bdpm-html-panels-v2'
PDF_NORMALIZATION_VERSION = 'raw-pdf'
PANEL_IDS = ('tabpanel-rcp-panel', 'tabpanel-notice-panel')


class RcpNormalizationError(ValueError):
    """Downloaded HTML cannot establish complete logical content."""


def _content_text(panel: Tag) -> str:
    # Validation only. Serialization below retains the original parsed panel.
    ignored = {'script', 'style', 'template', 'noscript', 'nav'}
    text = ' '.join(str(node) for node in panel.find_all(string=True)
                    if not isinstance(node, Comment)
                    and not any(parent.name in ignored for parent in node.parents))
    text = unicodedata.normalize('NFD', text.casefold().replace('’', "'"))
    return ' '.join(''.join(c for c in text if not unicodedata.combining(c)).split())


def _decode_html(content: bytes) -> str:
    # Byte-only policy: HTTP charset metadata never participates in identity.
    try:
        return content.decode('utf-8-sig', errors='strict')
    except UnicodeDecodeError:
        declared = EncodingDetector.find_declared_encoding(content[:2048], is_html=True)
        if declared not in ('windows-1252', 'cp1252'):
            raise RcpNormalizationError('HTML is not strict UTF-8 and has no supported Windows-1252 declaration') from None
        try:
            return content.decode('cp1252', errors='strict')
        except UnicodeDecodeError:
            raise RcpNormalizationError('HTML has invalid Windows-1252 bytes') from None


def normalize_bdpm_html(content: bytes) -> str:
    """Hash versioned, length-prefixed RCP then leaflet outer HTML, using html5lib.

    Validation is conservative: at least 500 non-navigation text characters and
    recognizable regulatory/patient section signals are required for each panel.
    Failure is a normalization issue, never a medicine availability decision.
    """
    soup = BeautifulSoup(_decode_html(content), 'html5lib')
    mains = soup.select('main#content[role="main"]')
    if len(mains) != 1:
        raise RcpNormalizationError('Expected exactly one main#content[role="main"]')
    panels: list[Tag] = []
    for panel_id in PANEL_IDS:
        matches = soup.find_all(id=panel_id)
        if len(matches) != 1:
            raise RcpNormalizationError(f'Expected exactly one #{panel_id}')
        panel = matches[0]
        if not any(parent is mains[0] for parent in panel.parents):
            raise RcpNormalizationError(f'#{panel_id} is outside main')
        if any(parent.get('id') in PANEL_IDS for parent in panel.parents):
            raise RcpNormalizationError('Required panels must not be nested')
        panels.append(panel)
    rcp, leaflet = (_content_text(panel) for panel in panels)
    # Comparison only: Word-generated headings may split words ("P osologie").
    # Keep the original panel serialization and its identity entirely unchanged.
    rcp_heading_text = re.sub(r'\s+', '', rcp)
    leaflet_heading_text = re.sub(r'\s+', '', leaflet)
    rcp_patterns = (
        r'1[.)-]denomination', r'2[.)-]compositionqualitative',
        r'4\.1[.)-]?indicationstherapeutiques',
        r'4\.2[.)-]?posologie',
        r'4\.3[.)-]?contre',
        r'4\.5[.)-]?interactions',
        r'4\.8[.)-]?effetsindesirables',
    )
    if len(rcp) < 500 or not all(re.search(pattern, rcp_heading_text) for pattern in rcp_patterns):
        raise RcpNormalizationError('RCP panel lacks meaningful regulatory section content')
    if (len(leaflet) < 500
            or not all(term in leaflet_heading_text for term in (
                'dansquelscas', 'quellessontlesinformations', 'effetsindesirables', 'commentconserver'))
            or not any('comment' + verb in leaflet_heading_text
                       for verb in ('prendre', 'utiliser', 'recevoir'))):
        raise RcpNormalizationError('Leaflet panel lacks meaningful patient section content')
    fingerprint = hashlib.sha256()
    fingerprint.update(b'BDPM_HTML_NORMALIZATION\0')
    fingerprint.update(BDPM_HTML_NORMALIZATION_VERSION.encode('ascii') + b'\0')
    for panel_id, panel in zip(PANEL_IDS, panels):
        label = panel_id.encode('ascii')
        content = panel.encode('utf-8', formatter='minimal')
        for value in (label, content):
            fingerprint.update(len(value).to_bytes(8, 'big'))
            fingerprint.update(value)
    return fingerprint.hexdigest()


def validate_pdf(content: bytes) -> None:
    """Existing acquisition envelope check; no PDF text extraction."""
    if re.match(rb'%PDF-(?:1\.[0-7]|2\.0)(?:\r|\n)', content) is None or not content.rstrip().endswith(b'%%EOF'):
        raise RcpNormalizationError('Missing PDF header or end marker')
