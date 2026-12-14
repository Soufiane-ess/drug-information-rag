"""Resolve official RCP locations from BDPM HTML; never extract document content."""

from collections.abc import Iterable
import base64
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import math
import re
from typing import Literal
import unicodedata
from urllib.parse import quote, urljoin, urlsplit

from bs4 import BeautifulSoup, Tag, UnicodeDammit
import httpx

from drug_data_sync.bdpm.cis_repository import BdpmCisCandidate


BDPM_ORIGIN = 'https://base-donnees-publique.medicaments.gouv.fr'
USER_AGENT = 'drug-information-rag/0.1 (BDPM RCP reference resolver)'
RcpResolutionStatus = Literal['AVAILABLE', 'TEMPORARILY_UNAVAILABLE', 'NOT_AVAILABLE', 'NOT_APPLICABLE_HOMEOP', 'UNRESOLVED']
RcpSource = Literal['BDPM', 'EMA']
RcpDocumentType = Literal['HTML', 'PDF']
RcpErrorCode = Literal['INVALID_CIS', 'TIMEOUT', 'TRANSPORT_ERROR', 'HTTP_ERROR', 'REDIRECT_ERROR',
                       'RESPONSE_TOO_LARGE', 'UNEXPECTED_CONTENT_TYPE', 'DECODING_ERROR']


@dataclass(frozen=True)
class RcpResolutionError:
    code: RcpErrorCode
    message: str


@dataclass(frozen=True)
class RcpReference:
    source: RcpSource
    document_type: RcpDocumentType
    url: str
    language: str | None
    requested_cis: str | None = None
    document_cis: str | None = None
    relation_type: Literal['DIRECT', 'GENERIC_REFERENCE', 'IMPORTED_MEDICINE_REFERENCE'] = 'DIRECT'
    resolution_method: Literal['DIRECT_RCP', 'DIRECT_REFERENCE_LINK', 'GENERIC_GROUP'] = 'DIRECT_RCP'
    generic_group_id: str | None = None


@dataclass(frozen=True)
class RcpPageEvidence:
    """Original non-document response, serialized in the existing batch report."""

    raw_sha256: str
    content_base64: str
    content_type: str | None
    retrieved_at: str


@dataclass(frozen=True)
class RcpResolutionResult:
    cis: str
    source_page_url: str
    references: tuple[RcpReference, ...]
    status: RcpResolutionStatus
    reason: str
    response_url: str | None = None
    http_status: int | None = None
    error: RcpResolutionError | None = None
    page_evidence: RcpPageEvidence | None = None


def bdpm_page_url(cis: str) -> str:
    return f'{BDPM_ORIGIN}/medicament/{quote(cis, safe="")}/extrait'


def _text(value: str) -> str:
    # Signal comparison only: candidate metadata and returned document URLs stay untouched.
    value = unicodedata.normalize('NFD', value.casefold().replace('’', "'"))
    return ' '.join(''.join(c for c in value if not unicodedata.combining(c)).split())


RCP_TITLE = 'resume des caracteristiques du produit'
SECTION_TITLES = ('denomination du medicament', 'composition qualitative et quantitative',
                  'forme pharmaceutique', 'donnees cliniques')


def _mentions_rcp(text: str) -> bool:
    return RCP_TITLE in text or re.search(r'\brcp\b', text) is not None


def is_ema_document_url(url: str) -> bool:
    """Whether this is an official EMA product-information PDF location."""
    try:
        parts = urlsplit(url)
        return (parts.scheme == 'https' and parts.hostname in {'www.ema.europa.eu', 'ema.europa.eu'}
                and parts.username is None and parts.password is None and parts.port in (None, 443)
                and re.fullmatch(r'/(?:[a-z]{2}/)?documents/product-information/[^/]+(?:/[^/]+)*\.pdf', parts.path, re.IGNORECASE) is not None)
    except ValueError:
        return False


def _ema_language(url: str) -> str | None:
    # Only the filename's explicit two-letter suffix is used, never the path locale.
    match = re.search(r'_([a-z]{2})\.pdf$', urlsplit(url).path, re.IGNORECASE)
    return match[1].lower() if match is not None else None


def _bdpm_absence_reason(soup: BeautifulSoup, cis: str) -> str | None:
    """Recognize the BDPM unavailable page or a complete descriptive-only fiche."""
    main = soup.select_one('main#content[role="main"]')
    if main is None:
        return None
    # Ignore navigation and inert content, without altering the original response.
    main = BeautifulSoup(str(main), 'html.parser')
    for node in main.find_all(['nav', 'aside']):
        node.decompose()
    unavailable = ("le medicament demande n'existe pas ou il n'entre pas dans le perimetre "
                   'de la base de donnees publique sur le medicament')
    if any(_text(p.get_text(' ', strip=True)).rstrip('. ') == unavailable
           for p in main.find_all('p')):
        return 'BDPM_UNAVAILABLE'
    fiche = main.select_one('#tabpanel-fiche-info-panel[role="tabpanel"]')
    fiche_tab = main.select_one('[role="tab"][aria-controls="tabpanel-fiche-info-panel"]')
    if fiche is None or fiche_tab is None:
        return None
    # Missing indications alone never proves absence of an RCP. Require actual
    # descriptive data and matching CIS provenance, plus no active RCP tab/content.
    metadata = fiche.select_one('#autreInfo')
    composition = fiche.select_one('#list-composition-substances-active')
    if (metadata is None or composition is None or not composition.get_text(strip=True)
            or re.search(r'codecis:' + re.escape(cis) + r'\b',
                         re.sub(r'\s+', '', _text(metadata.get_text(' ', strip=True)))) is None):
        return None
    if "date de l'autorisation :" not in _text(fiche.get_text(' ', strip=True)):
        return None
    if any(_mentions_rcp(_text(tab.get_text(' ', strip=True)))
           or tab.get('aria-controls') == 'tabpanel-rcp-panel'
           for tab in main.find_all(role='tab')):
        return None
    rcp = main.find(id='tabpanel-rcp-panel')
    if rcp is not None and rcp.get_text(strip=True):
        return None
    return 'BDPM_NO_RCP'


def classify_rcp_html(cis: str, html: str) -> RcpResolutionResult:
    """Pure classification of an official BDPM response; no section/content extraction.

    Explicit unavailability phrases are deliberately narrow. Lack of a tab/link,
    a generic 'unavailable' message, or procedure metadata never proves absence.
    """
    source_url = bdpm_page_url(cis)
    soup = BeautifulSoup(html, 'html.parser')
    for node in soup.find_all(['script', 'style', 'noscript', 'template']):
        node.decompose()
    panels: list[Tag] = []
    for tab in soup.find_all(role='tab'):
        if _mentions_rcp(_text(tab.get_text(' ', strip=True))):
            target = tab.get('aria-controls')
            panel = soup.find(id=target) if isinstance(target, str) else None
            if isinstance(panel, Tag):
                panels.append(panel)
    areas: list[Tag] = panels or [soup]
    direct = False
    ema_urls: set[str] = set()
    unrecognized_rcp_link = False
    temporary = False
    absent = False
    base = soup.find('base', href=True)
    base_href = base.get('href') if isinstance(base, Tag) else None
    try:
        link_base = urljoin(source_url, base_href) if isinstance(base_href, str) else source_url
    except ValueError:
        link_base = source_url
    for area in areas:
        has_title = any(_text(t.get_text(' ', strip=True)) == RCP_TITLE
                        for t in area.find_all(['title', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'p']))
        headings: set[int] = set()
        for tag in area.find_all(['h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'p', 'span', 'a', 'strong']):
            # Navigation links are not proof that actual RCP sections are embedded.
            if (tag.find_parent(['nav', 'aside']) is not None
                    or tag.find_parent('a', href=True) is not None
                    or (tag.name == 'a' and tag.has_attr('href'))):
                continue
            text = _text(tag.get_text(' ', strip=True))
            for number, title in enumerate(SECTION_TITLES, 1):
                if re.fullmatch(rf'{number}\s*[.)-]\s*{re.escape(title)}', text):
                    headings.add(number)
        direct |= has_title and headings == {1, 2, 3, 4}
        for anchor in area.find_all('a', href=True):
            href = anchor.get('href')
            if not isinstance(href, str) or not href.strip():
                continue
            label = _text(anchor.get_text(' ', strip=True))
            context = (bool(panels) or _mentions_rcp(label)
                       or 'product information' in label or 'informations sur le produit' in label)
            try:
                url = urljoin(link_base, href)
            except ValueError:
                if context and not href.strip().startswith('#'):
                    unrecognized_rcp_link = True
                continue
            if is_ema_document_url(url) and context:
                ema_urls.add(url)
            elif context and not href.strip().startswith('#'):
                # A present document link rejected by validation is not absence.
                # Keep it unresolved for manual verification, never use a group
                # reference as a substitute for this direct acquisition.
                try:
                    download = urlsplit(url).path.lower().endswith('.pdf')
                except ValueError:
                    download = False
                if download or _mentions_rcp(label) or 'product information' in label or 'informations sur le produit' in label:
                    unrecognized_rcp_link = True
        # Only explicit block messages count, not navigation labels or arbitrary prose.
        for tag in area.find_all(['p', 'li', 'h1', 'h2', 'h3', 'h4', 'div']):
            text = _text(tag.get_text(' ', strip=True)).rstrip('.! ')
            subject = r'(?:le rcp|le resume des caracteristiques du produit)'
            if panels:
                subject = r'(?:le rcp|le resume des caracteristiques du produit|ce document|le document)'
            temporary |= re.fullmatch(subject + r' est (?:temporairement indisponible|en cours de (?:mise en ligne|publication|mise a jour))', text) is not None
            absent |= re.fullmatch(
                r"(?:ce medicament ne (?:dispose pas|possede pas) de (?:rcp|resume des caracteristiques du produit)"
                r"|aucun (?:rcp|resume des caracteristiques du produit) n'existe pour ce medicament)", text) is not None
    references = [RcpReference('EMA', 'PDF', url, _ema_language(url)) for url in ema_urls]
    if direct:
        references.append(RcpReference('BDPM', 'HTML', source_url, None))
    # URL order is deterministic presentation only, not language/source ranking.
    documents = tuple(replace(r, requested_cis=cis, document_cis=cis)
                      for r in sorted(references, key=lambda reference: reference.url))
    evidence_states = sum((bool(documents), temporary, absent))
    if evidence_states > 1:
        # Keep independently evidenced documents visible even when page state conflicts.
        return RcpResolutionResult(cis, source_url, documents, 'UNRESOLVED', 'CONFLICTING_EVIDENCE')
    if documents:
        return RcpResolutionResult(cis, source_url, documents, 'AVAILABLE', 'OFFICIAL_DOCUMENT_REFERENCES')
    if unrecognized_rcp_link:
        return RcpResolutionResult(cis, source_url, (), 'UNRESOLVED', 'UNRECOGNIZED_RCP_LINK_MANUAL_REVIEW')
    # This explicit page-level policy is outside RCP panels on common-name pages.
    # Both assertions are required; document references above always take precedence.
    page_text = _text(soup.get_text(' ', strip=True))
    if (re.search(r'\bce medicament est un medicament homeopathique a nom commun soumis a enregistrement\b', page_text)
            and re.search(r'\baucune indication therapeutique, aucune posologie et aucune notice ne sont attribuees '
                          r'aux medicaments homeopathiques a nom commun(?:\s*\.|$)', page_text)):
        return RcpResolutionResult(cis, source_url, (), 'NOT_APPLICABLE_HOMEOP', 'HOMEOPATHIC_COMMON_NAME_NO_RCP')
    if temporary:
        return RcpResolutionResult(cis, source_url, (), 'TEMPORARILY_UNAVAILABLE', 'EXPLICIT_TEMPORARY_MESSAGE')
    if absent:
        return RcpResolutionResult(cis, source_url, (), 'NOT_AVAILABLE', 'EXPLICIT_NO_RCP_MESSAGE')
    absence_reason = _bdpm_absence_reason(soup, cis)
    if absence_reason is not None:
        return RcpResolutionResult(cis, source_url, (), 'NOT_AVAILABLE', absence_reason)
    return RcpResolutionResult(cis, source_url, (), 'UNRESOLVED', 'UNRECOGNIZED_HTML')


def is_bdpm_cis_page_url(url: str, cis: str) -> bool:
    """Whether a location stays on the official BDPM page for this CIS."""
    try:
        parts = urlsplit(url)
        return (parts.scheme == 'https' and parts.netloc == urlsplit(BDPM_ORIGIN).netloc
                and parts.path.rstrip('/') == f'/medicament/{cis}/extrait' and not parts.fragment)
    except ValueError:
        return False


def _relationship_soup(html: str) -> BeautifulSoup:
    soup = BeautifulSoup(html, 'html.parser')
    for node in soup.find_all(['script', 'style', 'noscript', 'template', 'nav', 'aside']):
        node.decompose()
    return soup


def _official_link(anchor: Tag, base: str) -> str | None:
    href = anchor.get('href')
    if not isinstance(href, str):
        return None
    try:
        parts = urlsplit(urljoin(base, href))
        if (parts.scheme not in ('http', 'https') or parts.hostname != urlsplit(BDPM_ORIGIN).hostname
                or parts.username is not None or parts.password is not None
                or parts.port is not None or parts.query or parts.fragment):
            return None
        return BDPM_ORIGIN + parts.path
    except ValueError:
        return None


def _medicine_cis(anchor: Tag, base: str) -> str | None:
    url = _official_link(anchor, base)
    match = re.fullmatch(r'/medicament/([0-9]{8})/extrait', urlsplit(url).path) if url else None
    return match[1] if match else None


class RcpResolver:
    """Sequential, bounded HTTP resolution; caller owns the injected httpx client.

    No retries, document downloads, persistence or candidate filtering.
    Input CIS are never deduplicated; identical document URLs collapse only per CIS.
    Technical failures have status UNRESOLVED plus a non-null structured error.
    Unrecognized official HTML has error=None, so the two outcomes remain distinct.
    """

    def __init__(self, client: httpx.Client, *, timeout: float = 20.0,
                 max_response_bytes: int = 4 * 1024 * 1024, max_redirects: int = 5) -> None:
        if not math.isfinite(timeout) or timeout <= 0 or max_response_bytes <= 0 or max_redirects < 0:
            raise ValueError('Require positive timeout/response limit and nonnegative redirect limit')
        self.client = client
        self.timeout = timeout
        self.max_response_bytes = max_response_bytes
        self.max_redirects = max_redirects

    def resolve(self, candidate: BdpmCisCandidate) -> RcpResolutionResult:
        result, html = self._fetch(candidate.cis)
        if (result.references or result.reason == 'UNRECOGNIZED_RCP_LINK_MANUAL_REVIEW' or result.status == 'NOT_APPLICABLE_HOMEOP'
                or (result.status == 'NOT_AVAILABLE' and result.reason != 'BDPM_NO_RCP')
                or result.error or html is None):
            return result
        soup = _relationship_soup(html)
        imported: set[str] = set()
        for paragraph in soup.select('p.text-aip, p[aria-labelledby="heading-indications-therapeutiques"]'):
            context = _text(paragraph.get_text(' ', strip=True))
            if ("importation parallele du medicament" in context
                    or ('specialite de reference' in context and "importation parallele" in context)):
                for anchor in paragraph.find_all('a', href=True):
                    target = _medicine_cis(anchor, result.source_page_url)
                    if target and target != candidate.cis:
                        imported.add(target)
        documents: list[RcpReference] = []
        for target in sorted(imported):
            direct, _ = self._fetch(target)
            if direct.status == 'AVAILABLE':
                documents.extend(replace(r, requested_cis=candidate.cis,
                    relation_type='IMPORTED_MEDICINE_REFERENCE', resolution_method='DIRECT_REFERENCE_LINK')
                    for r in direct.references)
        if documents:
            return replace(result, references=tuple(documents), status='AVAILABLE',
                           reason='INDIRECT_IMPORTED_MEDICINE_REFERENCE')
        groups: set[tuple[str, str]] = set()
        for anchor in soup.find_all('a', href=True):
            url = _official_link(anchor, result.source_page_url)
            match = re.fullmatch(r'/medicament/affiche/groupe-generique/' + candidate.cis + r'/([0-9]+)',
                                 urlsplit(url).path) if url else None
            if match and url is not None:
                groups.add((url, match[1]))
        targets: set[tuple[str, str]] = set()
        for url, group in sorted(groups):
            _, group_html = self._fetch(candidate.cis, url)
            if group_html is None:
                continue
            page = _relationship_soup(group_html)
            for section in page.select('main .display-full'):
                heading = section.find('h4')
                if not heading or 'liste des medicaments du groupe generique' not in _text(heading.get_text(' ', strip=True)):
                    continue
                for area in section.select('.section-telechargement-container__description'):
                    text = _text(area.get_text(' ', strip=True))
                    if not ('en gras' in text and 'medicament(s) de reference' in text):
                        continue
                    for anchor in area.select('ul[role="list"] > li[role="listitem"] > a.fr-text-bold'):
                        target = _medicine_cis(anchor, url)
                        if target and target != candidate.cis:
                            targets.add((target, group))
        # Fetch each owner once, while retaining every evidenced group association.
        for target in sorted({target for target, _ in targets}):
            direct, _ = self._fetch(target)
            if direct.status == 'AVAILABLE':
                for _, group in sorted(pair for pair in targets if pair[0] == target):
                    documents.extend(replace(r, requested_cis=candidate.cis, relation_type='GENERIC_REFERENCE',
                        resolution_method='GENERIC_GROUP', generic_group_id=group) for r in direct.references)
        if documents:
            return replace(result, references=tuple(documents), status='AVAILABLE', reason='INDIRECT_GENERIC_REFERENCE')
        return result

    def _fetch(self, cis: str, page_url: str | None = None) -> tuple[RcpResolutionResult, str | None]:
        source_url = page_url or bdpm_page_url(cis)
        current = source_url
        status: int | None = None

        def failure(code: RcpErrorCode, message: str) -> tuple[RcpResolutionResult, None]:
            return RcpResolutionResult(cis, source_url, (), 'UNRESOLVED', 'TECHNICAL_FAILURE',
                                current if status is not None else None, status, RcpResolutionError(code, message)), None

        if re.fullmatch(r'[0-9]{8}', cis) is None:
            return failure('INVALID_CIS', 'Expected an eight-digit CIS string')
        try:
            for redirect in range(self.max_redirects + 1):
                status = None
                with self.client.stream('GET', current, timeout=self.timeout, follow_redirects=False,
                                        headers={'User-Agent': USER_AGENT, 'Accept': 'text/html, application/xhtml+xml'}) as response:
                    status = response.status_code
                    if status in (301, 302, 303, 307, 308):
                        location = response.headers.get('location')
                        if not location or redirect == self.max_redirects:
                            return failure('REDIRECT_ERROR', 'Missing Location or redirect limit exceeded')
                        try:
                            target = urljoin(current, location)
                        except ValueError:
                            return failure('REDIRECT_ERROR', 'Malformed redirect Location')
                        if not (is_bdpm_cis_page_url(target, cis) if page_url is None else target == page_url):
                            return failure('REDIRECT_ERROR', f'Redirect outside the official page for this CIS: {target}')
                        current = target
                        continue
                    if status != 200:
                        return failure('HTTP_ERROR', f'HTTP {status}')
                    media_type = response.headers.get('content-type', '').split(';', 1)[0].strip().lower()
                    if media_type not in ('text/html', 'application/xhtml+xml'):
                        return failure('UNEXPECTED_CONTENT_TYPE', f'Expected HTML, got {media_type!r}')
                    length = response.headers.get('content-length', '')
                    if length.isdecimal() and int(length) > self.max_response_bytes:
                        return failure('RESPONSE_TOO_LARGE', 'Content-Length exceeds configured limit')
                    body = bytearray()
                    for chunk in response.iter_bytes(chunk_size=65536):
                        body.extend(chunk)
                        if len(body) > self.max_response_bytes:
                            return failure('RESPONSE_TOO_LARGE', 'Decoded response exceeds configured limit')
                    try:
                        if response.charset_encoding:
                            html = bytes(body).decode(response.charset_encoding, errors='strict')
                        else:
                            decoded = UnicodeDammit(bytes(body), is_html=True)
                            if decoded.unicode_markup is None or decoded.contains_replacement_characters:
                                return failure('DECODING_ERROR', 'Cannot decode HTML without replacement characters')
                            html = decoded.unicode_markup
                    except (LookupError, UnicodeError) as exc:
                        return failure('DECODING_ERROR', str(exc))
                    result = classify_rcp_html(cis, html)
                    evidence = None
                    if result.reason in ('BDPM_NO_RCP', 'BDPM_UNAVAILABLE'):
                        evidence = RcpPageEvidence(
                            hashlib.sha256(body).hexdigest(), base64.b64encode(body).decode('ascii'),
                            response.headers.get('content-type'), datetime.now(timezone.utc).isoformat())
                    return replace(result, response_url=str(response.url), http_status=status,
                                   page_evidence=evidence), html
        except httpx.InvalidURL as exc:
            return failure('REDIRECT_ERROR', str(exc))
        except httpx.TimeoutException as exc:
            return failure('TIMEOUT', str(exc))
        except httpx.HTTPError as exc:
            return failure('TRANSPORT_ERROR', f'{type(exc).__name__}: {exc}')
        raise AssertionError('Unreachable redirect loop')

    def resolve_many(self, candidates: Iterable[BdpmCisCandidate]) -> tuple[RcpResolutionResult, ...]:
        return tuple(self.resolve(candidate) for candidate in candidates)
