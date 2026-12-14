"""MEDIS-33 direct EMA projection. Drafts only; no medical admission/publication.

Native page views are consumed and released. Only text/events, selected PNGs and
review diagnostics survive; no technical document model or RAWDICT cache.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, asdict
import hashlib
import math
from pathlib import Path
import re
from statistics import median

import pymupdf

from .rcp_ema_pdf import open_ema_pdf
from .rcp_ema_qualification import EmaDocument, qualify_catalog, catalogue_documents, status_assertions
from .rcp_html_render import publish_png, png_dimensions
from .rcp_sections import Heading, Text, TableImage, Section, MedicineStatus, Document, KNOWN, REQUIRED, SIGNALS, folded, structure_issues

REVISION = 'ema-cis-sections-v30'
_FIGURE_ORDER_MARGIN = 72 * 2 / 2.54
_BULLET = '['+re.escape('•●○◦∙·‣⁃\uf0b7o*–—-')+']'

# Match documented numbering and title variants without stemming arbitrary text.
_NUMBER_VARIANTS = {
    '4': ('donneeclinique',),
    '4.1': ('indicationtherapeutique',),
    '4.3': ('contreindication',),
    '4.4': ('miseengarde',),
    '4.5': ('interactionavecdautresmedicaments',),
    '4.7': ('effetsurlaptitude',),
    '4.8': ('effetindesirable',),
    '5': ('proprietepharmacologique',),
    '5.1': ('proprietepharmacodynamique',),
    '5.2': ('proprietepharmacocinetique',),
    '5.3': ('donneedesecurite',),
    '6': ('donneepharmaceutique',),
    '6.2': ('incompatibilite',),
    '6.4': ('precautionparticuliere',),
    '6.6': ('precautionparticuliere',),
    '12': ('instructionpour',),
}

# Full title equivalents observed in MEDIS-35, scoped to their source number.
_TITLE_EQUIVALENTS = {
    '3': ('Informations pharmaceutique',),
    '5.2': ('Propriétés pharmacodynamiques',),
    '6.6': (
        'Instructions pour l’utilisation et la manipulation',
        'Instructions pour l’utilisation, la manipulation et l’élimination',
    ),
    '7': ('Marketing authorisation holder',),
}

_EXPECTED_TITLES = {
    '1': 'Dénomination du médicament',
    '2': 'Composition qualitative et quantitative',
    '3': 'Forme pharmaceutique',
    '4': 'Données cliniques',
    '4.1': 'Indications thérapeutiques',
    '4.2': 'Posologie et mode d’administration',
    '4.3': 'Contre-indications',
    '4.4': 'Mises en garde spéciales et précautions d’emploi',
    '4.5': 'Interactions avec d’autres médicaments et autres formes d’interactions',
    '4.6': 'Fertilité, grossesse et allaitement',
    '4.7': 'Effets sur l’aptitude à conduire des véhicules et à utiliser des machines',
    '4.8': 'Effets indésirables',
    '4.9': 'Surdosage',
    '5': 'Propriétés pharmacologiques',
    '5.1': 'Propriétés pharmacodynamiques',
    '5.2': 'Propriétés pharmacocinétiques',
    '5.3': 'Données de sécurité préclinique',
    '6': 'Données pharmaceutiques',
    '6.1': 'Liste des excipients',
    '6.2': 'Incompatibilités',
    '6.3': 'Durée de conservation',
    '6.4': 'Précautions particulières de conservation',
    '6.5': 'Nature et contenu de l’emballage extérieur',
    '6.6': 'Précautions particulières d’élimination et de manipulation',
    '7': 'Titulaire de l’autorisation de mise sur le marché',
    '8': 'Numéro(s) d’autorisation de mise sur le marché',
    '9': 'Date de première autorisation/de renouvellement de l’autorisation',
    '10': 'Date de mise à jour du texte',
    '11': 'Dosimétrie',
    '12': 'Instructions pour la préparation des radiopharmaceutiques',
}
_CANONICAL_TITLES = {folded(title) for title in _EXPECTED_TITLES.values()} | {
    folded(title) for titles in _TITLE_EQUIVALENTS.values() for title in titles
}
_NUMBERED_LINE = re.compile(r'^\s*(\d{1,2}(?:\.\d+)*)[.)]?(?:\s+(.*)|$)')


@dataclass(frozen=True)
class TableZone:
    page: int
    bbox: tuple[float, float, float, float]  # displayed cropbox points
    section: str
    reviewer: str
    evidence: str
    notes_complete: bool = False


@dataclass(frozen=True)
class FigureZone:
    page: int
    bbox: tuple[float, float, float, float]
    reviewer: str
    evidence: str


@dataclass(frozen=True)
class ProjectionReview:
    raw_sha256: str
    tables: tuple[TableZone, ...] = ()
    figures: tuple[FigureZone, ...] = ()


@dataclass
class Projection:
    documents: list[EmaDocument] = field(default_factory=list)
    diagnostics: list[dict] = field(default_factory=list)
    captures: list[dict] = field(default_factory=list)
    image_sha256: dict[str, str] = field(default_factory=dict)
    manifest: dict = field(default_factory=dict)


def script_text(fragment: dict) -> str:
    text = fragment['text']
    if fragment['script'] != 'superscript' or not text.strip():
        return text
    # Match MEDIS-28 convention; do not infer subscripts or repair magnitudes.
    alphabet = '0123456789+-=()'
    value = text.strip()
    converted = value.translate(str.maketrans(alphabet, '⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾')) if all(c in alphabet for c in value) else '^{'+value+'}'
    return text[:len(text)-len(text.lstrip())] + converted + text[len(text.rstrip()):]


def _title_prefix_matches(title: str, prefix: str) -> bool:
    if title.startswith(prefix):
        return True
    if len(prefix) < 6:
        return False
    # Compare against a prefix of similar length, allowing two letter edits.
    row = list(range(len(prefix)+1))
    for k, char in enumerate(title[:len(prefix)+2], 1):
        next_row = [k]
        for j, expected in enumerate(prefix, 1):
            next_row.append(min(row[j]+1, next_row[-1]+1, row[j-1]+(char != expected)))
        if k >= len(prefix)-2 and next_row[-1] <= 2:
            return True
        row = next_row
    return False


def section_heading(events: list[dict], index: int) -> tuple[str, str, int] | None:
    event = events[index]
    if event['kind'] != 'line':
        return None
    match = re.fullmatch(r'\s*(\d{1,2}(?:\.\d+)*)[.)]?\s*(.*?)\s*', event['text'], re.S)
    if not match or match[1] not in KNOWN:
        return None
    number, title, used = match[1], match[2], 1
    if not title and index+1 < len(events):
        nxt = events[index+1]
        if nxt['kind'] != 'line' or nxt['page'] != event['page']:
            return None
        title, used = nxt['text'].strip(), 2
    # Native PDF spans may split one heading into individual words.
    while index+used < len(events):
        previous = events[index+used-1]
        following = events[index+used]
        left, right = previous.get('native_bbox'), following.get('native_bbox')
        if not (left and right and following['kind']=='line' and following['page']==event['page']
                and following.get('owner')==event.get('owner')):
            break
        fragment = following['text'].strip()
        same_row = abs(left[1]-right[1]) <= 3 and left[2]-2 <= right[0] <= left[2]+32
        first = events[index].get('native_bbox')
        wrapped = (title.isupper() and fragment.isupper() and first
                   and first[0]-2 <= right[0] <= first[0]+45
                   and 0 < right[1]-left[1] <= (left[3]-left[1])*1.3)
        if not fragment or not (same_row or wrapped):
            break
        title = ' '.join((title, fragment)).strip()
        used += 1
    signals = [SIGNALS[number], *_NUMBER_VARIANTS.get(number, ())]
    if number == '6.1': signals.append('listesdesexcipients')
    if number == '4': signals.append('informationscliniques')
    if number == '4.6': signals += ['grossesse', 'fecondite']
    if number == '9': signals.append('datedelapremiere')
    normalized_title = folded(title)
    if any(normalized_title == folded(equivalent) for equivalent in _TITLE_EQUIVALENTS.get(number, ())):
        return number, title, used
    return (number, title, used) if any(_title_prefix_matches(normalized_title, signal) for signal in signals) else None


def _preidentified_sections(lines: list[dict]) -> tuple[dict[int, dict], set[int]]:
    """Freeze source headings before zones can capture or exclude their lines."""
    indices=[i for i,line in enumerate(lines) if line['text'].strip()]
    visible=[lines[i] for i in indices]
    markers={};members=set()
    for offset,index in enumerate(indices):
        if index in members or lines[index]['span_kind']!='rcp':continue
        found=section_heading(visible,offset)
        if found is None:continue
        number,title,used=found
        consumed=indices[offset:offset+used]
        if any(lines[i]['owner']!=lines[index]['owner'] for i in consumed):continue
        markers[index]=dict(lines[index],kind='section',section_heading=(number,title))
        members.update(consumed)
    return markers,members


def _embedded_title(text: str, titles: set[str]) -> list[tuple[str, str, str]]:
    """Find complete expected titles after a sentence boundary, retaining source spelling."""
    characters = [(char, offset) for offset, original in enumerate(text) for char in folded(original)]
    normalized = ''.join(char for char, _ in characters)
    matches = []
    for title in titles:
        for match in re.finditer(re.escape(title), normalized):
            start = characters[match.start()][1]
            end = characters[match.end()-1][1]+1
            before, after = text[:start].strip(), text[end:].strip()
            if before and not before.endswith(('.', '!', '?')):
                continue
            if end < len(text) and text[end].isalnum():
                continue
            matches.append((before, text[start:end], after))
    return matches


def _section_recoveries(lines: list[dict]) -> tuple[dict[int, dict], dict[int, str]]:
    """Recover uniquely supported headings between confirmed neighbours in the same RCP."""
    markers, members = _preidentified_sections(lines)
    recovered: dict[int, dict] = {}
    stripped: dict[int, str] = {}
    order = list(_EXPECTED_TITLES)
    for left, right in zip(markers, list(markers)[1:]):
        if lines[left]['owner'] != lines[right]['owner']:
            continue
        lower = order.index(markers[left]['section_heading'][0])
        upper = order.index(markers[right]['section_heading'][0])
        pending = order[lower+1:upper]
        if not pending:
            continue
        candidates: dict[str, list[tuple[int, str, str, str, str, int]]] = {n: [] for n in pending}
        titles = {n: {folded(t) for t in (_EXPECTED_TITLES[n], *_TITLE_EQUIVALENTS.get(n, ()))} for n in pending}
        required_gap = [n for n in pending if n in REQUIRED]
        for index in range(left+1, right):
            if index in members or not (match := _NUMBERED_LINE.match(lines[index]['text'].strip())):
                continue
            number, body = match[1], match[2] or ''
            if number not in KNOWN:
                continue
            following = index+1
            while following < right and not lines[following]['text'].strip():
                following += 1
            split = not body and following < right and lines[following]['page'] == lines[index]['page']
            title = lines[following]['text'].strip() if split else body
            number_box = lines[index].get('native_bbox')
            title_box = lines[following].get('native_bbox') if split else None
            same_row = abs(number_box[1]-title_box[1]) <= 3 if number_box and title_box else None
            # A full title with the wrong number is usable only inside a single required gap.
            if len(required_gap) == 1:
                expected = required_gap[0]
                if number != expected and same_row is not False and folded(title) in titles[expected]:
                    candidates[expected].append((following if split else index, title, '', '',
                                                 'section_number_recovered', index))
                    continue
            if number not in candidates:
                continue
            previous_candidates = len(candidates[number])
            length = len(body.strip())
            if length > 150:
                for before, found, after in _embedded_title(body, titles[number]):
                    candidates[number].append((index, found, before, after, 'section_title_relocated', index))
            for position in range(index+1, right):
                line = lines[position]
                if line['page'] != lines[index]['page'] or _NUMBERED_LINE.match(line['text'].strip()):
                    break
                if length + len(line['text'].strip()) > 150:
                    for before, found, after in _embedded_title(line['text'], titles[number]):
                        candidates[number].append((position, found, before, after,
                                                   'section_title_relocated', index))
                length += len(line['text'].strip())+1
            if not body and same_row is not True and len(candidates[number]) == previous_candidates and following < right and title and (
                    (not split or folded(title) not in _CANONICAL_TITLES)
                    and not _NUMBERED_LINE.match(lines[following]['text'].strip())):
                candidates[number].append((index, _EXPECTED_TITLES[number], '', '',
                                           'section_title_supplied', index))
        # A gap may contain multiple numbered candidates. Only accept them in source order.
        unique = [(number, choices[0]) for number, choices in candidates.items() if len(choices) == 1]
        positions = [choice[0] for _, choice in unique]
        if positions != sorted(set(positions)):
            continue
        for number, (position, title, before, after, code, number_index) in unique:
            recovered[position] = dict(section_heading=(number, title), before=before, after=after,
                                       recovery_code=code, number_index=number_index,
                                       source_number=lines[number_index]['text'].strip().split()[0].rstrip('.)'))
            if position != number_index:
                matched = _NUMBERED_LINE.match(lines[number_index]['text'].strip())
                stripped[number_index] = (matched[2] or '') if code == 'section_title_relocated' and matched else ''
    return recovered, stripped


def adverse_rows(rows: list[list[str | None]]) -> list[str]:
    """Only a complete rectangular grid with explicit three-way headers.

    No implicit category propagation, splitting of cells, or note interpretation.
    Category grouping is admitted only when it preserves the original row order.
    """
    aliases = {'categorie': 'category', 'classedesystemesdorganes': 'category',
               'frequence': 'frequency', 'effetsindesirables': 'effect'}
    if not rows or len(rows[0]) != 3:
        raise ValueError('En-têtes catégorie/fréquence/effet non explicites')
    header = [aliases.get(folded(c or '')) for c in rows[0]]
    if set(header) != {'category', 'frequency', 'effect'}:
        raise ValueError('En-têtes catégorie/fréquence/effet non explicites')
    groups: list[tuple[str, list[str]]] = []
    for row in rows[1:]:
        if len(row) != 3 or any(c is None or not c.strip() for c in row):
            raise ValueError('Fusion, cellule vide ou association implicite')
        values = dict(zip(header, (' '.join((c or '').split()) for c in row)))
        category = values['category']
        if not groups or groups[-1][0] != category:
            if any(c == category for c, _ in groups):
                raise ValueError('Regroupement des catégories modifierait l’ordre source')
            groups.append((category, []))
        groups[-1][1].append(f"{values['frequency']} : {values['effect']}")
    if not groups:
        raise ValueError('Tableau sans effets')
    return [category+' — '+' ; '.join(effects) for category, effects in groups]


def _box(f: dict) -> pymupdf.Rect:
    return pymupdf.Rect(f['locator']['bbox'] or f['locator']['native_bbox'])


def _visible(f: dict) -> bool:
    return f['kind'] != 'text' or bool(f['text'].strip())


def _illustration(fragment: dict) -> bool:
    """A raster rule/tiny layout tile is not an independently visible figure."""
    if fragment['kind']!='image':return False
    box=_box(fragment)
    return min(box.width,box.height)>3


def _ink_box(fragment: dict, page: pymupdf.Page) -> pymupdf.Rect:
    """Visible characters, not whitespace-expanded span boxes; trace stays native."""
    boxes=[pymupdf.Rect(c['bbox'])*page.rotation_matrix
           for c in fragment.get('chars',[]) if c['c'].strip()]
    if not boxes:return _box(fragment)
    box=pymupdf.Rect(boxes[0])
    for other in boxes[1:]:box|=other
    return box


def _text_groups(lines: list[dict]) -> list[list[int]]:
    """Spatial paragraphs within native blocks, split at blanks and list items.

    A native block can include a footnote and the independent prose below it.
    Conversely, a wrapped annotation must never be excluded one line at a time.
    """
    groups=[]
    blocks={line['block'] for line in lines}
    for block in blocks:
        members=[];previous=None;previous_text=''
        for index,line in enumerate(lines):
            if line['block']!=block:continue
            fs=[f for f in line['fragments'] if f['kind']=='text' and _visible(f)]
            if not fs:
                if members:groups.append(members);members=[]
                previous=None;continue
            box=pymupdf.Rect(_box(fs[0]))
            for f in fs[1:]:box|=_box(f)
            marker=bool(re.match(r'^\s*(?:'+_BULLET+r'|(?:\d+|[A-Z])[.)])(?:\s|$)',line['text']))
            previous_marker=bool(re.fullmatch(r'\s*(?:'+_BULLET+r'|(?:\d+|[A-Z])[.)])\s*',previous_text))
            if previous is not None and (box.y0-previous.y1>max(box.height,previous.height)*.8
                    and previous_text.rstrip().endswith(('.', '!', '?'))
                    or marker and not previous_marker
                    or abs(box.y0-previous.y0)<box.height*.5 and box.x0>previous.x1+6 and not previous_marker):
                groups.append(members);members=[]
            members.append(index);previous=box;previous_text=line['text']
        if members:groups.append(members)
    return sorted(groups,key=lambda group:group[0])


def _order_position(fragments: list[dict]) -> float | None:
    """Horizontal text baselines, unaffected by unusual glyph bounding boxes."""
    if any(abs(f.get('direction',(1.,0.))[1])>.01 or f.get('writing_mode',0) for f in fragments):
        return None
    ys=[c['origin'][1] for f in fragments for c in f.get('chars',[]) if c['c'].strip()]
    return float(median(ys)) if ys else min(_box(f).y0 for f in fragments)


def source_section_numbers(qualification: dict) -> set[str]:
    """Presence in clinical source spans, independent of projected sections."""
    numbers=set()
    for span in qualification['spans']:
        if span['kind']!='rcp':continue
        for index in range(span['start'],span['end']):
            line=qualification['source_lines'][index]
            text=qualification.get('source_cleaning',{}).get(str(index),{}).get('text',line['text'])
            marker=re.fullmatch(r'\s*(\d{1,2}(?:\.\d+)*)[.)]?(?:\s+.*)?',text)
            if marker and marker[1] in KNOWN:numbers.add(marker[1])
    return numbers


def _vector_graphic_boxes(page: pymupdf.Page, lines: list[dict]) -> list[pymupdf.Rect]:
    boxes=[]
    # Page backgrounds can otherwise join an unrelated table and graph into
    # one drawing cluster.
    drawings = [d for d in page.get_drawings()
                if d['rect'].get_area() < page.rect.get_area()*.85]
    for native in page.cluster_drawings(drawings=drawings,y_tolerance=40,final_filter=False):
        box=native*page.rotation_matrix
        if box.width<80 or box.height<60:continue
        nearby=[]
        for l in lines:
            fs=[f for f in l['fragments'] if _visible(f)]
            if fs and (box+(-45,-15,15,40)).contains(_box(fs[0])):nearby.append(l)
        # Axis ticks sit to the left of the drawing. Percentages inside a
        # dose/result grid are cell values, even when a header says "semaines".
        ticks=[l for l in nearby if re.fullmatch(r'\s*[-−+]?\d+(?:[.,]\d+)?\s*%?\s*',l['text'])
               and all(_box(f).x1<=box.x0+5 for f in l['fragments'] if _visible(f))]
        tick_rows = {round(min(_box(f).y0 for f in l['fragments'] if _visible(f))/5) for l in ticks}
        if len(tick_rows)<3 or not any(re.fullmatch(r'\s*(?:Mois|Semaines?|Jours?)\s*',l['text'],re.I) for l in nearby):continue
        for l in nearby:
            for f in l['fragments']:
                if _visible(f):box|=_box(f)
        boxes.append(box)
    return boxes


def _captioned_vector_regions(page: pymupdf.Page, lines: list[dict]) -> list[pymupdf.Rect]:
    """Use a figure caption to localize vector drawings for the order fallback."""
    captions = [_box(f) for line in lines if re.match(r'^\s*figure\s+\d+\b', line['text'], re.I)
                for f in line['fragments'] if f['kind'] == 'text' and _visible(f)]
    if not captions:
        return []
    drawings = [d for d in page.get_drawings()
                if d['rect'].get_area() < page.rect.get_area()*.85]
    regions = []
    for cluster in page.cluster_drawings(drawings=drawings, y_tolerance=30, final_filter=False):
        box = cluster * page.rotation_matrix
        if box.width >= 60 and box.height >= 20 and any(
                caption.x0 < box.x1 and box.x0 < caption.x1
                and -3 <= box.y0-caption.y1 <= _FIGURE_ORDER_MARGIN for caption in captions):
            regions.append(box)
    return regions


def _ambiguous_graphic_lines(lines: list[dict], regions: list[pymupdf.Rect],
                             table_regions: Sequence[pymupdf.Rect] = ()) -> set[int]:
    """Find isolated labels close enough to a graphic to have uncertain ownership."""
    candidates = set()
    if not regions and not table_regions:
        return candidates
    for group in _text_groups(lines):
        text = ' '.join(lines[index]['text'].strip() for index in group)
        if (len(text) > 65 or len(text.split()) > 9 or text.endswith(('.', '!', '?', ';'))
                or re.match(r'^\s*'+_BULLET+r'?\s*(?:ne\s|utilis|inject|administr|prendre|prépar|vérif|conserv|si\s|vous\s|votre\s|retir|éviter)',text,re.I)):
            continue
        for index in group:
            box = pymupdf.Rect()
            for fragment in lines[index]['fragments']:
                if fragment['kind'] == 'text' and _visible(fragment):
                    box |= _box(fragment)
            if box.is_empty:
                continue
            near_figure = any(region.intersects(box+(0,-_FIGURE_ORDER_MARGIN,0,_FIGURE_ORDER_MARGIN))
                              for region in regions)
            near_table = len(group) == 1 and any((region+(-12,-12,12,12)).intersects(box)
                                                 for region in table_regions)
            if near_figure or near_table:
                candidates.add(index)
    return candidates


def _column_marker(text: str) -> bool:
    return bool(re.fullmatch(r'\s*(?:\d+[.)]|[A-Za-z][.)]|[A-Z]|'+_BULLET+r')\s*',text))


def _has_table_columns(box: pymupdf.Rect, lines: list[dict]) -> bool:
    cells=[]
    for line in lines:
        fs=[f for f in line['fragments'] if f['kind']=='text' and _visible(f)]
        if not fs or _column_marker(line['text']):continue
        cell=pymupdf.Rect(_box(fs[0]))
        for f in fs[1:]:cell|=_box(f)
        if box.intersects(cell):cells.append((cell,line['text'].strip()))
    return any(a.x1+3<b.x0 and abs((a.y0+a.y1-b.y0-b.y1)/2)<20
               and not (left.isdigit() and right.isupper() and len(right.split())>=2 and b.x0-a.x0<60)
               for a,left in cells for b,right in cells)


def _drawing_segments(drawings: list[dict]) -> list[pymupdf.Rect]:
    """A single PDF path can contain an entire grid/frame, not one border."""
    segments=[]
    for drawing in drawings:
        if drawing['type']=='f' and all(v>=.98 for v in drawing.get('fill') or (1,1,1)):
            continue  # A white text/background fill is not a visible border.
        for item in drawing['items']:
            if item[0]=='l':segments.append(pymupdf.Rect(item[1],item[2]).normalize())
            elif item[0]=='qu':
                q=item[1]
                segments.extend(pymupdf.Rect(a,b).normalize() for a,b in
                                [(q.ul,q.ur),(q.ur,q.lr),(q.lr,q.ll),(q.ll,q.ul)])
            elif item[0]=='re':
                r=item[1]
                segments.extend([pymupdf.Rect(r.x0,r.y0,r.x1,r.y0),pymupdf.Rect(r.x0,r.y1,r.x1,r.y1),
                                 pymupdf.Rect(r.x0,r.y0,r.x0,r.y1),pymupdf.Rect(r.x1,r.y0,r.x1,r.y1)])
    return segments


def _column_table_boxes(page: pymupdf.Page, lines: list[dict], occupied: list[pymupdf.Rect]) -> list[pymupdf.Rect]:
    """SDK text-table proposals, bounded by repeated native column alignments.

    A text proposal often spans the whole page. Only repeated rows and their
    wrapped cells survive; full-width prose is a boundary, not a cell.
    """
    cells=[]
    administrative=_administrative_lines(lines)
    events=[dict(kind='line',page=line.get('page',0),text=line['text']) for line in lines]
    headings=set()
    for index in range(len(events)):
        found=section_heading(events,index)
        if found:headings.update(range(index,index+found[2]))
    for index,line in enumerate(lines):
        fs=[f for f in line['fragments'] if f['kind']=='text' and _visible(f)]
        if not fs or index in administrative or index in headings or _column_marker(line['text']):continue
        box=pymupdf.Rect(_ink_box(fs[0],page))
        for f in fs[1:]:box|=_ink_box(f,page)
        if any(b.intersects(box) for b in occupied):continue
        cells.append((index,box))
    pairs=[(a,b) for _,a in cells for _,b in cells
           if a.x1+8<b.x0 and abs(a.y0-b.y0)<max(a.height,b.height)*.8]
    if len(pairs)<3:return []
    finder=page.find_tables(strategy='text',use_layout=False)
    if finder is None:raise ValueError('Détecteur de tableaux sans résultat exploitable')
    proposals=finder.tables
    group_for={index:n for n,group in enumerate(_text_groups(lines)) for index in group}
    boxes=[]
    for proposal in proposals:
        candidate=pymupdf.Rect(proposal.bbox)*page.rotation_matrix
        anchors=[(a,b) for a,b in pairs if candidate.intersects(a) and candidate.intersects(b)]
        # Shared starts and at least three distinct rows distinguish aligned
        # cells from an occasional side note or two independent columns.
        for left,right in anchors:
            rows=[(a,b) for a,b in anchors if abs(a.x0-left.x0)<8 and abs(b.x0-right.x0)<8]
            if len({round(a.y0/8) for a,_ in rows})<3:continue
            box=pymupdf.Rect(rows[0][0])
            for a,b in rows:box|=a;box|=b
            gutter=(max(a.x1 for a,_ in rows)+min(b.x0 for _,b in rows))/2
            row_groups={group_for[index] for index,cell in cells if any(
                abs(cell.y0-a.y0)<max(cell.height,a.height)*.8 for a,_ in rows)}
            prose_groups={group_for[index] for index,cell in cells if cell.x0<gutter<cell.x1}
            # Complete the last wrapped row, stopping before prose crossing
            # the column gutter or a paragraph gap.
            for index,cell in sorted(cells,key=lambda item:(item[1].y0,item[1].x0)):
                if group_for[index] not in row_groups:continue
                if cell.y0<box.y0 or cell.y0-box.y1>cell.height*.9:continue
                if cell.x0<gutter<cell.x1:continue
                if cell.x0>=box.x0-2 and (cell.x1<=max(box.x1,candidate.x1)+cell.height
                        or abs(cell.x0-right.x0)<8):box|=cell
            for index,cell in sorted(cells,key=lambda item:(-item[1].y1,item[1].x0)):
                if group_for[index] in prose_groups:continue
                if cell.y1>box.y1 or box.y0-cell.y1>cell.height*1.25:continue
                if cell.x0<gutter<cell.x1:continue
                if cell.x0>=box.x0-8 and cell.x1<=max(box.x1,candidate.x1)+cell.height:box|=cell
            if not any(b.intersects(box) for b in occupied) and not any(b.intersects(box) for b in boxes):
                boxes.append((box+(-1,-1,1,1)) & page.rect)
    return boxes


def _table_drawings(page: pymupdf.Page, lines: list[dict]) -> list[dict]:
    """White fills and text underlines are not evidence of table borders."""
    text=[_ink_box(f,page) for line in lines for f in line['fragments']
          if f['kind']=='text' and _visible(f)]
    def underline(native):
        box=native*page.rotation_matrix
        return box.height<=2 and box.width>0 and any(
            abs(box.x0-t.x0)<=3 and abs(box.x1-t.x1)<=max(3,t.width*.1)
            and t.y0+t.height*.65<=box.y0<=t.y1+3 for t in text)
    result=[]
    for drawing in page.get_drawings():
        if drawing['type']=='f' and all(v>=.98 for v in drawing.get('fill') or (1,1,1)):continue
        parts=_drawing_segments([drawing])
        if underline(drawing['rect']) or parts and all(underline(part) for part in parts):continue
        result.append(drawing)
    return result


def _ruled_table_boxes(page: pymupdf.Page, lines: list[dict], graphics: list[pymupdf.Rect]) -> list[pymupdf.Rect]:
    """SDK drawing clusters recover open-sided grids, without interpreting cells."""
    drawings=_table_drawings(page,lines); boxes=[]
    images=[_box(f) for line in lines for f in line['fragments'] if _illustration(f)]
    for native in page.cluster_drawings(drawings=drawings,y_tolerance=40,final_filter=False):
        box=native*page.rotation_matrix
        if box.width<80 or box.height<12 or any(box.intersects(image) for image in [*images,*graphics]):continue
        parts=[rect*page.rotation_matrix for rect in _drawing_segments(drawings)
               if (native+(-1,-1,1,1)).contains(rect)]
        horizontal={round(p.y0) for p in parts if p.width>60 and p.height<2}
        vertical={round(p.x0) for p in parts if p.height>8 and p.width<2}
        if len(horizontal)<2 and not (horizontal and len(vertical)>=2):continue
        if not _has_table_columns(box,lines):continue
        # A nearby explicit figure caption disqualifies a graph grid.
        if any(re.match(r'^\s*Figure\s+\w+\s*:',l['text'],re.I)
               and any(0<=box.y0-_box(f).y1<80 for f in l['fragments'] if _visible(f)) for l in lines):continue
        original=box+(-2,-2,2,2)
        for line in lines:
            fragments=[f for f in line['fragments'] if _visible(f)]
            if fragments and all(original.contains(_ink_box(f,page)) for f in fragments):
                for f in fragments:box|=_ink_box(f,page)
        box=(box+(-1,-1,1,1)) & page.rect
        boxes.append(box)
    return boxes


def _captioned_table_boxes(page: pymupdf.Page, lines: list[dict],
                           obstacles: list[pymupdf.Rect]) -> list[pymupdf.Rect]:
    """Recover the outer frame of a captioned table from aligned horizontal rules."""
    caption_pattern = re.compile(r'^\s*tableau\s+\d+[a-z]?(?=\s|[.:]|$)', re.I)
    if not any(caption_pattern.match(line['text']) for line in lines):
        return []
    text_boxes = []
    for line in lines:
        fragments = [f for f in line['fragments'] if f['kind'] == 'text' and _visible(f)]
        if not fragments:
            continue
        box = pymupdf.Rect()
        for fragment in fragments:
            box |= _ink_box(fragment, page)
        if not box.is_empty:
            text_boxes.append((box, line['text'].strip(), line.get('block'),
                               max(f.get('size', box.height) for f in fragments)))
    captions = sorted(
        (box for box, text, _, _ in text_boxes if caption_pattern.match(text)),
        key=lambda box: box.y0,
    )
    if not captions:
        return []
    strokes = sorted((part * page.rotation_matrix for part in _drawing_segments(_table_drawings(page, lines))),
                     key=lambda part: (part.y0, part.x0))
    rules: list[pymupdf.Rect] = []
    for part in strokes:
        if part.height > 1 or part.width < 10:
            continue
        if rules and abs(rules[-1].y0-part.y0) < .25 and part.x0 <= rules[-1].x1+5:
            rules[-1].x1 = max(rules[-1].x1, part.x1)
        else:
            rules.append(pymupdf.Rect(part))
    rules = [rule for rule in rules if rule.width >= page.rect.width*.45]
    anchored = []
    for caption in captions:
        top = next((rule for rule in rules if 0 <= rule.y0-caption.y1 <= 45
                    and rule.x0-12 <= caption.x0 <= rule.x0+40), None)
        if top is not None:
            anchored.append((caption, top))
    # A reference to another table inside a cell does not delimit this table.
    markers = [pymupdf.Rect(line['native_bbox'])*page.rotation_matrix for line in lines
               if line.get('native_bbox') and re.fullmatch(r'\s*[a-z*†‡]\s*', line.get('native_text',''))]
    boxes = []
    for index, (caption, top) in enumerate(anchored):
        next_caption = anchored[index+1][0].y0 if index+1 < len(anchored) else page.rect.y1
        bottoms = [rule for rule in rules if top.y0+20 < rule.y0 < next_caption
                   and abs(rule.x0-top.x0) <= 5 and abs(rule.x1-top.x1) <= 5]
        # A header separator and a distinct closing rule distinguish a table
        # from a caption followed by an isolated pair of decorative strokes.
        if not bottoms or bottoms[-1].y0-bottoms[0].y0 <= 3:
            continue
        bottom = bottoms[-1]
        box = pymupdf.Rect(min(top.x0,bottom.x0), caption.y0, max(top.x1,bottom.x1), bottom.y0)
        box |= caption
        if any(box.intersects(obstacle) for obstacle in obstacles) or not _has_table_columns(box, lines):
            continue
        table_sizes = [size for rect, _, _, size in text_boxes if top.y0 <= rect.y0 < bottom.y0]
        small_note_size = median(table_sizes)*.9 if table_sizes else 0
        below = sorted((item for item in text_boxes if bottom.y0 <= item[0].y0 < next_caption),
                       key=lambda item: (item[0].y0, item[0].x0))
        previous_note = None
        for note, text, block, size in below:
            if (note.y0-box.y1 > note.height or note.x0 < box.x0-12 or note.x0 > box.x0+35
                    or re.match(r'^(?:figure|tableau)\b', text, re.I)
                    or section_heading([dict(kind='line', text=text)], 0)):
                break
            marked = re.match(r'^(?:notes?\s*:|[A-Za-z]{1,6}\s*=|[*†‡]|[a-z0-9][.)]?\s+\S)', text, re.I)
            separate_marker = any(0 <= note.x0-marker.x1 <= note.height*1.5
                                  and marker.y0 < note.y1 and note.y0 < marker.y1 for marker in markers)
            continuation = previous_note is not None and block == previous_note
            small = size <= small_note_size
            if not (marked or separate_marker or continuation or small):
                break
            box |= note
            previous_note = block
        boxes.append((box+(-1,-1,1,1)) & page.rect)
    return boxes


def _complete_table_notes(box: pymupdf.Rect, page: pymupdf.Page, lines: list[dict]) -> pymupdf.Rect:
    """Keep an adjacent marked footnote whole instead of cutting its first line."""
    result=pymupdf.Rect(box)
    for group in _text_groups(lines):
        if not re.match(r'^\s*[*†‡]',lines[group[0]]['text']):continue
        fragments=[f for i in group for f in lines[i]['fragments'] if f['kind']=='text' and _visible(f)]
        first=_ink_box(fragments[0],page)
        if abs(first.x0-box.x0)>20 or not -first.height<=first.y0-box.y1<=first.height:continue
        for fragment in fragments:result|=_ink_box(fragment,page)
    return (result+(-.5,-.5,.5,.5)) & page.rect if result!=box else result


def _administrative_lines(lines: list[dict]) -> set[int]:
    """Telephone directories in nonclinical source contexts only; retain all text."""
    phones=[]
    for i,line in enumerate(lines):
        if line['span_kind']=='rcp':continue
        if re.search(r'(?:t[eé]l(?:[eé]phone)?|tel|tlf|τηλ|тел|puh|sími)\s*[/.:]|\+\d[\d ()-]{6,}',line['text'],re.I):
            fs=[f for f in line['fragments'] if _visible(f)]
            if fs:phones.append((i,_box(fs[0])))
    if len(phones)<2 or max(b.x0 for _,b in phones)-min(b.x0 for _,b in phones)<100:return set()
    top=min(b.y0 for _,b in phones)-60;bottom=max(b.y1 for _,b in phones)+40
    return {i for i,l in enumerate(lines) if l['span_kind']!='rcp' and any(
        top<=_box(f).y0 and _box(f).y1<=bottom for f in l['fragments'] if _visible(f))
        and not re.match(r'^\s*(?:\d+[.)]|utilis|inject|administr|ne pas|si\s|avant\s|prépar|conserv)',l['text'],re.I)}


def _illustrated_column_boxes(page: pymupdf.Page, lines: list[dict],
                              drawings: list[dict]) -> list[pymupdf.Rect]:
    """Find open-sided illustrated panels bounded by repeated vertical rules."""
    images = [_box(f) for line in lines for f in line['fragments'] if _illustration(f)]
    if len(images) < 2:
        return []
    segments = sorted((part * page.rotation_matrix for part in _drawing_segments(drawings)),
                      key=lambda part: (part.x0, part.y0))
    rails: list[pymupdf.Rect] = []
    for part in segments:
        if part.width > 2 or part.height < 12:
            continue
        if rails and abs(part.x0-rails[-1].x0) <= .25 and part.y0 <= rails[-1].y1+3:
            rails[-1].y1 = max(rails[-1].y1, part.y1)
        else:
            rails.append(pymupdf.Rect(part))
    boxes = []
    for rail in rails:
        if rail.height < 90:
            continue
        aligned = [part for part in rails if abs(part.y0-rail.y0) <= 4 and abs(part.y1-rail.y1) <= 4]
        columns: list[float] = []
        for part in aligned:
            if not columns or part.x0-columns[-1] >= 30:
                columns.append(part.x0)
        if len(columns) < 3:
            continue
        illustrated_columns = sum(any(
            left <= (image.x0+image.x1)/2 <= right and
            rail.y0-4 <= image.y0 < image.y1 <= rail.y1+4 for image in images
        ) for left,right in zip(columns, columns[1:]))
        if illustrated_columns >= 2:
            box = pymupdf.Rect(columns[0], rail.y0, max(part.x1 for part in aligned), rail.y1)
            if not any(other.contains(box) for other in boxes):
                boxes.append(box)
    return boxes


def _warning_boxes(page, lines: list[dict], table_boxes: list[pymupdf.Rect], *, illustrated_only: bool = False) -> list[pymupdf.Rect]:
    """Whole warning/illustrated frames; figures take priority over tables."""
    drawings=page.get_drawings(); candidates=[]
    for drawing in drawings:
        if drawing['type']=='f' and all(v>=.98 for v in drawing.get('fill') or (1,1,1)):
            continue
        for item in drawing['items']:
            if item[0]=='re' and item[1].width>20 and item[1].height>8:
                candidates.append((item[1],drawing.get('color')))
    for box in page.cluster_drawings(drawings=drawings,x_tolerance=2,y_tolerance=2,final_filter=False):
        if box.width<20 or box.height<8:continue
        parts=[rect for rect in _drawing_segments(drawings) if (box+(-1,-1,1,1)).contains(rect)]
        # Decorative paths can extend a cluster past its enclosing frame.
        # Bound the frame by its long straight borders, not those path extents.
        borders=[p for p in parts if p.height<2 and p.width>box.width*.3
                 or p.width<2 and p.height>box.height*.3]
        if borders:
            # Rect unions ignore zero-area line segments.
            box=pymupdf.Rect(min(p.x0 for p in borders),min(p.y0 for p in borders),
                             max(p.x1 for p in borders),max(p.y1 for p in borders))
        def coverage(intervals,lo,hi):
            end=lo
            for a,b in sorted(intervals):
                if a>end+2:return False
                end=max(end,b)
            return end>=hi-2
        if all(coverage([(p.x0,p.x1) for p in parts if p.height<2 and abs(p.y0-y)<2],box.x0,box.x1)
               for y in (box.y0,box.y1)) and all(
                coverage([(p.y0,p.y1) for p in parts if p.width<2 and abs(p.x0-x)<2],box.y0,box.y1)
                for x in (box.x0,box.x1)):
            candidates.append((box,None))
    boxes=_illustrated_column_boxes(page,lines,drawings) if illustrated_only else []
    for native,color in candidates:
        box=native*page.rotation_matrix
        members=[l for l in lines if any(box.contains(_box(f)) for f in l['fragments'] if _visible(f))]
        text=' '.join(l['text'] for l in members)
        coloured=color is not None and max(color)-min(color)>.2
        warning=re.match(r'^\s*(?:attention|avertissement|warning|danger|important|ne pas|mise en garde)\b',text,re.I)
        illustrated=any(_illustration(f) and box.contains(_box(f))
                        for l in members for f in l['fragments'])
        practical=any(re.match(r'^\s*(?:\d+[.)]\s*)?(?:pr[eé]par|utilis|inject|administr|prendre|en\s+\w+ant|ouvr)',
                               l['text'],re.I) for l in members)
        accepted=illustrated if illustrated_only else coloured or warning or illustrated
        if text.strip() and accepted and box not in boxes:boxes.append(box)
    return boxes


def _automatic_figure_text(page, lines: list[dict], table_boxes: list[pymupdf.Rect], graphics: list[pymupdf.Rect]) -> dict[int,str]:
    """Classify complete spatial paragraphs, never isolated ends of instructions."""
    frames=_warning_boxes(page,lines,table_boxes)
    images=list(graphics)
    for line in lines:
        for f in line['fragments']:
            if _illustration(f) and not any(t.contains(_box(f)) for t in table_boxes):
                images.append(_box(f))
    merged=[]
    for native in images:
        box=pymupdf.Rect(native)
        hits=[b for b in merged if (b+(-1,-1,1,1)).intersects(box)]
        for other in hits:box|=other;merged.remove(other)
        merged.append(box)
    groups=[]
    for indices in _text_groups(lines):
        fragments=[f for i in indices for f in lines[i]['fragments'] if f['kind']=='text' and _visible(f)]
        box=pymupdf.Rect(_box(fragments[0]))
        for f in fragments[1:]:box|=_box(f)
        groups.append(dict(indices=indices,box=box,text=' '.join(lines[i]['text'] for i in indices),
                           size=max(f.get('size',99) for f in fragments),block=lines[indices[0]]['block']))
    captions=[g for g in groups if re.match(r'^\s*Figure\s+[\w-]+(?:\s*[:.]|\s*$)',g['text'],re.I)]
    leader_groups=set()
    for drawing in page.get_drawings():
        rect=drawing['rect']*page.rotation_matrix
        if rect.width<=15 or rect.height>=2 or not any((b+(-2,-2,2,2)).intersects(rect+(-.5,-.5,.5,.5)) for b in merged):continue
        for group in groups:
            if any((rect+(-10,-12,10,22)).intersects(_box(f)) for i in group['indices']
                   for f in lines[i]['fragments'] if f['kind']=='text' and _visible(f)):
                leader_groups.add(group['indices'][0])
    # Follow a numbered instruction sequence attached to the illustration,
    # stopping at an independent paragraph even inside the same native block.
    previous=None
    for group in groups:
        marker=re.match(r'^\s*(\d+)[.)]\s',group['text'])
        if (previous is not None and marker and previous[1]+1==int(marker[1])
                and previous[0]['block']==group['block']
                and previous[0]['indices'][0] in leader_groups):
            leader_groups.add(group['indices'][0])
        previous=(group,int(marker[1])) if marker else None
    reference_headings=set()
    heading_events=[dict(kind='line',page=l.get('page',0),text=l['text']) for l in lines]
    for index in range(len(lines)):
        found=section_heading(heading_events,index)
        if found:reference_headings.update(range(index,index+found[2]))
    references=[]
    for group in groups:
        if any(i in reference_headings for i in group['indices']):continue
        marker=re.match(r'^\s*([A-Z]|[0-9]{1,2})(?:[.)](?:\s+|$)|\s+|$)',group['text'])
        if not marker:continue
        references.append((marker[1],group))
        if group['text'].strip().rstrip('.)')==marker[1]:
            box=group['box']
            following=next((g for g in groups if 0<=g['box'].x0-box.x1<120
                and abs(g['box'].y0-box.y0)<max(box.height,g['box'].height)*.6),None)
            if following and not any(i in reference_headings for i in following['indices']):
                references.append((marker[1],following))
    # At least two labels and a graphic anchor, not an exhaustive label match.
    reference_groups=set()
    for label,group in references:
        peers=[(key,g) for key,g in references if abs(g['box'].x0-group['box'].x0)<120
               and abs(g['box'].y0-group['box'].y0)<250]
        if len({key for key,_ in peers})>=2 and any((b+(-100,-100,100,100)).intersects(g['box']) for b in merged for _,g in peers):
            reference_groups.update(g['indices'][0] for _,g in peers)
    excluded={}
    for group in groups:
        box,text=group['box'],group['text']
        if any(t.intersects(box) for t in table_boxes) and not any(b.contains(box) for b in frames):continue
        policy=None
        if any(b.contains(box) for b in frames):policy='framed_illustration_or_warning'
        elif any((b+(-5,-5,5,5)).contains(box) for b in merged):policy='text_inside_illustrated_panel'
        elif group in captions:policy='explicit_figure_caption'
        else:
            for caption in captions:
                cb=caption['box']
                if cb.y0-2<=box.y0<=cb.y0+40 and cb.x1<=box.x0<cb.x1+35:
                    policy='explicit_figure_caption';break
                nearby=[b for b in merged if b.x0<cb.x1 and cb.x0<b.x1 and -2<=cb.y0-b.y1<60]
                if not nearby:continue
                height=max(8,cb.height)
                right=min([c['box'].x0-3 for c in captions if c is not caption
                    and c['box'].x0>cb.x1 and abs(c['box'].y0-cb.y0)<height]
                    +[max(cb.x1,max(b.x1 for b in nearby))+height*2])
                region=pymupdf.Rect(cb.x0,cb.y1,right,cb.y1+height*6)
                dependent=re.search(r'\b(?:voir|see)\s+(?:la\s+)?figure\b|^\s*(?:'+_BULLET+r'\s*)?(?:dans ce cas|in this case)\b',text,re.I)
                if dependent and region.contains(box):policy='figure_associated_instruction';break
        protected=re.match(r'^\s*'+_BULLET+r'?\s*(?:ne pas utiliser|utilis|inject|administr|prendre|prépar|vérif|conserv|si\s|vous\s|votre\s|dans ce cas)',text,re.I)
        protected=bool(protected and len(text.split())>1)
        if policy is None and group['indices'][0] in reference_groups:
            policy='illustration_reference_list'
        if policy is None and not protected:
            if group['indices'][0] in leader_groups:
                policy='illustration_leader_annotation'
            elif re.fullmatch(r'\s*(?:avant utilisation|après utilisation|dispositif\s*à usage unique)\s*',text,re.I) and any(
                    (b+(-35,-40,35,40)).intersects(box) for b in merged):policy='illustration_label'
            elif group['size']<=10 and any((b+(-25,-25,25,25)).contains(box) for b in merged):
                policy='small_graphic_annotation'
            elif group['size']<=10 and re.match(r'^\s*[*†‡]',text) and any(
                    abs(box.x0-b.x0)<15 and 0<=box.y0-b.y1<group['size']*3 for b in merged):
                policy='figure_associated_note'
        if policy is not None:
            excluded.update({i:policy for i in group['indices']})
    # PDF producers may split a wrapped reference annotation across blocks.
    previous=None
    for group in sorted(groups,key=lambda g:(g['box'].y0,g['box'].x0)):
        first=group['indices'][0]
        if (previous is not None and previous['indices'][0] in excluded and first not in excluded
                and not previous['text'].rstrip().endswith(('.', '!', '?', ':', ';'))
                and group['text'].lstrip()[:1].islower()
                and 0<=group['box'].y0-previous['box'].y1<max(group['box'].height,previous['box'].height)
                and 0<=group['box'].x0-previous['box'].x0<max(group['box'].height,previous['box'].height)*3):
            excluded.update({i:'illustration_annotation_continuation' for i in group['indices']})
        previous=group
    # A separate bullet/step marker on the same line belongs to its annotation.
    for i,line in enumerate(lines):
        if not re.fullmatch(r'\s*(?:'+_BULLET+r'|[A-Z][.)]?|\d+[.)]?)\s*',line['text']):continue
        for f in line['fragments']:
            box=_box(f)
            if any(0<=_box(g).x0-box.x1<box.height*3 and abs(_box(g).y0-box.y0)<box.height/2
                   for j in excluded for g in lines[j]['fragments'] if _visible(g)):
                excluded[i]='illustration_marker';break
    # A standalone punctuation glyph can be part of the drawing even if its
    # font box extends outside it. Check the glyph separately from nearby prose.
    for i, line in enumerate(lines):
        if i in excluded or not re.fullmatch(r'\s*[,.;:…]\s*', line['text']):
            continue
        for fragment in line['fragments']:
            if fragment['kind'] != 'text' or not _visible(fragment):
                continue
            box = _box(fragment)
            center = pymupdf.Point((box.x0+box.x1)/2, (box.y0+box.y1)/2)
            if any(region.contains(center) for region in merged) and not any(
                    region.intersects(box) for region in table_boxes):
                excluded[i] = 'isolated_punctuation_inside_figure'
                break
    return excluded

def _formula_boxes(page: pymupdf.Page, lines: list[dict]) -> list[pymupdf.Rect]:
    """Two-dimensional equations only, kept as pixels without transcription."""
    text=[(l, _box(f)) for l in lines for f in l['fragments'] if f['kind']=='text' and _visible(f)]
    height=median([b.height for _,b in text]) if text else 12
    boxes=[]
    for line in lines:
        fs=[f for f in line['fragments'] if f['kind']=='text' and _visible(f)]
        if not fs or not re.search(r'[=∑∫√]',line['text']):continue
        box=pymupdf.Rect(_box(fs[0]))
        for f in fs[1:]:box|=_box(f)
        stacked=box.height>height*1.6
        if not stacked:
            for bar in _drawing_segments(page.get_drawings()):
                bar=bar*page.rotation_matrix
                if bar.height>2 or bar.width<15 or not (box+(-height*8,-height,height*8,height)).intersects(bar+(-.5,-.5,.5,.5)):continue
                side=box.x1<bar.x0+height or box.x0>bar.x1-height
                operands=bool(re.search(r'\d.*[*/×−+\-]|[*/×−+\-].*\d',line['text']))
                if not side and not operands:continue
                above=any(b.y1<=bar.y0+3 and bar.x0<b.x1 and b.x0<bar.x1 and bar.y0-b.y1<height for _,b in text)
                below=any('=' not in term['text'] and b.y0>=bar.y0-3 and bar.x0<b.x1 and b.x0<bar.x1
                          and b.y0-bar.y0<height*1.5 for term,b in text)
                stacked=above and below
                if stacked:
                    for _,term in text:
                        if term.x0<bar.x1 and bar.x0<term.x1 and term.y0>bar.y0-height*2 and term.y1<bar.y1+height*2:box|=term
                    break
        if not stacked:continue
        # Include neighbouring terms on the equation band, not nearby prose.
        for _,b in text:
            if b.y0>=box.y0-2 and b.y1<=box.y1+2 and max(b.x0-box.x1,box.x0-b.x1,0)<height*2:
                box|=b
        box=(box+(-2,-2,2,2)) & page.rect
        if not any(old.intersects(box) for old in boxes):boxes.append(box)
    return boxes


def _verified_rows(table, fragments: list[dict], page: pymupdf.Page) -> list[list[str | None]]:
    """Compare every SDK cell to its own native text, never a global word bag."""
    rows = table.extract()
    covered: set[int] = set()
    for ri, row in enumerate(table.rows):
        if ri >= len(rows) or len(row.cells) != len(rows[ri]):
            raise ValueError('Grille et cellules textuelles divergentes')
        for ci, cell in enumerate(row.cells):
            if cell is None:
                raise ValueError('Cellule fusionnée')
            box = pymupdf.Rect(cell) * page.rotation_matrix
            selected = [i for i, f in enumerate(fragments) if box.intersects(_box(f))]
            if any(not box.contains(_box(fragments[i])) or i in covered for i in selected):
                raise ValueError('Fragment à cheval sur plusieurs cellules')
            native = ''
            previous_line = None
            for i in selected:
                f = fragments[i]
                line = (f['block_index'], f['line_index'])
                if previous_line is not None and line != previous_line:
                    native += ' '
                native += f['text']
                previous_line = line
            if ' '.join(native.split()) != ' '.join((rows[ri][ci] or '').split()):
                raise ValueError('Texte ou ordre différent dans une cellule source')
            covered.update(selected)
    if len(covered) != len(fragments):
        raise ValueError('Légende, note ou texte hors grille')
    return rows


def _withdrawn_exclusions(page: pymupdf.Page, lines: list[dict]) -> dict[int,str]:
    """Withdrawn PDFs: clear paragraphs only; never produce image content."""
    excluded={};obstacles=[]
    try:
        graphics=_vector_graphic_boxes(page,lines)
        finder=page.find_tables(use_layout=False)
        if finder is None:raise ValueError('Détecteur de tableaux indisponible')
        obstacles.extend(pymupdf.Rect(t.bbox)*page.rotation_matrix for t in finder.tables
                         if _has_table_columns(pymupdf.Rect(t.bbox)*page.rotation_matrix,lines))
        obstacles.extend(_ruled_table_boxes(page,lines,graphics))
        obstacles.extend(_column_table_boxes(page,lines,graphics))
        obstacles.extend(_formula_boxes(page,lines))
        obstacles.extend(_warning_boxes(page,lines,[],illustrated_only=False))
        obstacles.extend(graphics)
    except (ValueError,RuntimeError,TypeError):
        return {i:'layout_detection_failed' for i in range(len(lines))}
    boxes={}
    for i,line in enumerate(lines):
        fs=[f for f in line['fragments'] if f['kind']=='text' and _visible(f)]
        for f in line['fragments']:
            if f['kind']!='text':obstacles.append(_box(f));excluded[i]='nontext_content'
        if not fs:continue
        box=pymupdf.Rect(_ink_box(fs[0],page))
        for f in fs[1:]:box|=_ink_box(f,page)
        boxes[i]=box
        if line['text'].strip().isascii() and line['text'].strip().isdigit() and box.y0>page.rect.height*.93:
            excluded[i]='ambiguous_footer'
        if _order_position(fs) is None:
            excluded[i]='oriented_text';obstacles.append(box)
        if line.get('native_text','').strip() and not line['text'].strip():excluded[i]='cleaned_content'
    for i,box in boxes.items():
        if any(box.intersects(b) for b in obstacles):excluded[i]='table_graphic_or_overlap'
        if any(i!=j and box.intersects(other) for j,other in boxes.items()):excluded[i]='overlapping_text'
    previous={}
    for group in _text_groups(lines):
        # Do not keep a paragraph with a missing conflicting line.
        policy=next((excluded[i] for i in group if i in excluded),None)
        owner=lines[group[0]]['owner']
        group_boxes=[boxes[i] for i in group if i in boxes]
        if not group_boxes:continue
        if policy is None and group_boxes[0].y0<previous.get(owner,group_boxes[0].y0)-5:
            policy='native_order_conflict'
        if policy is None:
            previous[owner]=group_boxes[-1].y0
        else:
            excluded.update({i:policy for i in group})
    return excluded


def _simple_visual_order(page: pymupdf.Page, lines: list[dict], indices: list[int]) -> list[int] | None:
    """Map sorted PDF lines back to native indices without changing provenance."""
    if page.rotation:
        return None
    def key(box):
        return tuple(round(value, 2) for value in box)

    ordered = {}
    for block in page.get_text('dict', sort=True)['blocks']:
        for line in block.get('lines', []):
            ordered.setdefault(key(line['bbox']), len(ordered))
    ranks = []
    for index in indices:
        bbox = lines[index].get('native_bbox')
        if not bbox or key(bbox) not in ordered:
            return None
        ranks.append(ordered[key(bbox)])
    if len(set(ranks)) != len(indices):
        return None
    result = [index for _, index in sorted(zip(ranks, indices))]
    for a, b in zip(result, result[1:]):
        left, right = lines[a]['native_bbox'], lines[b]['native_bbox']
        if right[1] < left[1]-3:
            return None
        # A nearby list marker or a numbered heading is part of the same row.
        if (abs(left[1]-right[1]) <= 3 and left[2] < right[0]
                and not re.fullmatch(r'[0-9.]+', lines[a]['text'].strip())
                and not _inline_bullet(lines[a], lines[b])):
            return None
    return result


def _inline_bullet(marker: dict, body: dict) -> bool:
    left, right = marker.get('native_bbox'), body.get('native_bbox')
    return bool(left and right and marker['page'] == body['page']
                and re.fullmatch(r'[•●○◦∙·‣⁃\uf0b7]', marker['text'].strip())
                and abs(left[1]-right[1]) <= 3
                and 0 <= right[0]-left[2] <= 2*(left[3]-left[1]))


def _capture(page: pymupdf.Page, box: pymupdf.Rect, root: Path) -> tuple[Path, str]:
    if not page.rect.contains(box) or box.is_empty or box.is_infinite:
        raise ValueError('Zone de tableau hors page ou vide')
    scale = 2.0
    width = math.ceil(box.x1*scale)-math.floor(box.x0*scale)
    height = math.ceil(box.y1*scale)-math.floor(box.y0*scale)
    if width*height > 80_000_000:
        raise ValueError('Capture trop volumineuse ; aucune troncature autorisée')
    png = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=box, alpha=False).tobytes('png')
    actual = png_dimensions(png)
    if abs(actual[0]-width) > 1 or abs(actual[1]-height) > 1:
        raise ValueError('Dimensions de capture incompatibles avec la zone complète')
    return publish_png(root, png)


def _validate_review(review: ProjectionReview, sha: str, *, strict_tables: bool = True) -> None:
    if review.raw_sha256 != sha:
        raise ValueError('SHA RAW de la revue différent du document')
    for i, zone in enumerate(review.figures):
        rect=pymupdf.Rect(zone.bbox)
        if (type(zone.page) is not int or zone.page<1 or not zone.reviewer.strip() or not zone.evidence.strip()
                or not all(math.isfinite(v) for v in zone.bbox) or rect.is_empty or rect.is_infinite):
            raise ValueError('Zone de figure invalide')
        if any(z.page==zone.page and rect.intersects(pymupdf.Rect(z.bbox)) for z in (*review.tables,*review.figures[:i])):
            raise ValueError('Zones de figures/tableaux chevauchantes')
    for i, zone in enumerate(review.tables if strict_tables else ()):
        if (type(zone.page) is not int or zone.page < 1 or zone.section not in KNOWN
                or not zone.reviewer.strip() or not zone.evidence.strip()
                or not all(math.isfinite(v) for v in zone.bbox)):
            raise ValueError('Zone revue sans page, rubrique, relecteur ou justification valide')
        rect = pymupdf.Rect(zone.bbox)
        if rect.is_empty or rect.is_infinite:
            raise ValueError('Zone revue vide')
        if any(z.page == zone.page and rect.intersects(pymupdf.Rect(z.bbox)) for z in review.tables[:i]):
            raise ValueError('Zones revues chevauchantes')


def _page_number_exclusions(pdf: pymupdf.Document, source_lines: list[dict]) -> dict[int, dict]:
    """Exclude isolated or recurrent page numbers in the bottom margin.

    Qualification already retains line boxes. Inspect only page geometry here,
    not a second RAWDICT cache.
    """
    by_page: dict[int, list[tuple[int, dict]]] = {}
    for index,line in enumerate(source_lines):
        by_page.setdefault(line['page'],[]).append((index,line))
    approved = {}
    isolated_by_page: dict[int, list[tuple[int, pymupdf.Rect]]] = {}
    overlapped: list[tuple[int, dict, pymupdf.Rect]] = []
    for number, lines in by_page.items():
        page = pdf.load_page(number-1)
        if page.rotation:
            continue
        for index, line in lines:
            bbox = line.get('bbox')
            if not re.fullmatch(r'[0-9]+', line['text'].strip()) or not bbox:
                continue
            box = pymupdf.Rect(bbox)
            if (not page.rect.contains(box) or box.is_empty or box.y0+.25 < .90*page.rect.height
                    or box.width > 30 or box.height > 20):
                continue
            # A centered number matching the page can sit directly below a
            # paragraph. Require separation from text on the same row.
            centered = .35 <= (box.x0+box.x1)/2/page.rect.width <= .65
            vertical_margin = 0 if centered and line['text'].strip()==str(number) else 6
            neighbourhood = box + (-20,-vertical_margin,20,vertical_margin)
            neighbours = [pymupdf.Rect(other['bbox']) for other_index, other in lines
                          if other_index != index and (other['text']=='' or other['text'].strip())
                          and other.get('bbox') and neighbourhood.intersects(pymupdf.Rect(other['bbox']))]
            matching_footer = centered and line['text'].strip() == str(number)
            if neighbours:
                # Permit a small overlap with the bottom of the paragraph above,
                # never a number aligned on the same row as other content.
                if matching_footer and all(other.y0 < box.y0 and other.y1 <= box.y0+box.height/2
                                           for other in neighbours):
                    overlapped.append((index, line, box))
                continue
            approved[index] = dict(source_index=index, page=number, native_line=line['native_line'],
                                   text=line['text'], native_bbox=list(bbox), policy='isolated-footer-v6')
            if matching_footer:
                isolated_by_page.setdefault(number, []).append((index, box))
    for index, line, box in overlapped:
        number = line['page']
        references = [next((i for i, peer in isolated_by_page.get(adjacent, [])
                            if abs(peer.x0-box.x0) <= 3 and abs(peer.y0-box.y0) <= 3), None)
                      for adjacent in (number-1, number+1)]
        if None not in references:
            approved[index] = dict(source_index=index, page=number, native_line=line['native_line'],
                                   text=line['text'], native_bbox=list(box), policy='recurrent-footer-overlap',
                                   reference_source_indices=references)
    return approved


def review_from_dict(data: dict) -> ProjectionReview:
    return ProjectionReview(data['raw_sha256'],
        tuple(TableZone(**(z | {'bbox':tuple(z['bbox'])})) for z in data.get('tables',[])),
        tuple(FigureZone(**(z | {'bbox':tuple(z['bbox'])})) for z in data.get('figures',[])))


def project_ema_pdf(catalog_path: Path, raw_sha256: str, image_root: Path, *,
                    review: ProjectionReview | None = None) -> Projection:
    """Project candidates, keeping qualification/review diagnostics in the sidecar.

    Table detector uses ruled geometry and repeated columns, without model-based layout.
    A reviewed zone bounds capture context, not automatic medical certification.
    No editable/validated JSON or old artifacts are written by this function.
    """
    review = review or ProjectionReview(raw_sha256)
    _validate_review(review, raw_sha256,strict_tables=False)
    qualification = qualify_catalog(catalog_path, raw_sha256)
    result = Projection(diagnostics=list(qualification['diagnostics']))
    events: list[dict] = []
    spans = qualification['spans']
    owner = {i: index for index, span in enumerate(spans) for i in range(span['start'], span['end'])}
    cursor = 0
    cleaning=qualification.get('source_cleaning',{})
    withdrawn=bool(qualification.get('document_status')) or bool(qualification['source_statuses']) and all(
        any(word in folded(row.get('authorization_status') or '') for word in ('retire','abroge'))
        for row in qualification['source_statuses'])

    def issue(code: str, message: str, *, blocking: bool = True, **location):
        if code.startswith('table_') or code in {'vector_graphics_review','vector_audit_failed'}:
            blocking=False
        result.diagnostics.append(dict(code=code, message=message, blocking=blocking, **location))

    if review.figures:
        issue('figure_review_ignored','Anciennes zones manuelles de figures ignorées ; détection générique uniquement',blocking=False)
    with open_ema_pdf(catalog_path, raw_sha256) as reader:
        if any(z.page > reader.manifest['total_pages'] for z in review.figures):
            raise ValueError('Zone revue sur une page absente du RAW')
        active_tables=[]
        for zone in review.tables:
            try:
                _validate_review(ProjectionReview(raw_sha256,(zone,)),raw_sha256)
                if zone.page>reader.manifest['total_pages']:raise ValueError('Page de tableau absente du RAW')
            except (ValueError,TypeError,IndexError) as exc:
                issue('table_zone_invalid',str(exc),page=zone.page)
            else:active_tables.append(zone)
        page_numbers=_page_number_exclusions(reader.pdf,qualification['source_lines'])
        heading_lines = [
            dict(kind='line', page=line['page'], owner=owner[index],
                 span_kind=spans[owner[index]]['kind'], native_bbox=line.get('bbox'),
                 text='' if index in page_numbers else cleaning.get(str(index), {}).get('text', line['text']))
            for index, line in enumerate(qualification['source_lines'])
        ]
        recovered, stripped = _section_recoveries(heading_lines)
        for view in reader:
            page = reader.pdf.load_page(view['page']-1)
            # Same grouping as qualification; retain per-span typography separately.
            grouped: dict[tuple[int, int], list[dict]] = {}
            for f in view['fragments']:
                grouped.setdefault((f['block_index'], f.get('line_index', -1)), []).append(f)
            lines = []
            for fragments in grouped.values():
                source = qualification['source_lines'][cursor]
                plain = ''.join(f.get('text', '') for f in fragments)
                if source['page'] != view['page'] or source['text'] != plain:
                    raise ValueError('Qualification et primitives natives divergentes')
                replacement=cleaning.get(str(cursor))
                if replacement:
                    issue('native_text_cleaned','Caractère isolé ou séquence parasite exclu avant structuration',
                        blocking=False,raw_sha256=raw_sha256,page=view['page'],source_index=cursor,
                        text=source['text'],native_bbox=list(source['bbox']) if source.get('bbox') else None,
                        normalized_text=replacement['text'],policy=replacement['policy'])
                    # Preserve valid adjacent fragments and the unmodified native inventory.
                    remaining=replacement['text']
                    fragments=[dict(f, text='') if f['kind']=='text' else f for f in fragments]
                    if remaining:
                        first_text=next((i for i,f in enumerate(fragments) if f['kind']=='text'),None)
                        if first_text is not None:fragments[first_text]=dict(fragments[first_text],text=remaining)
                lines.append(dict(kind='line', page=view['page'], owner=owner[cursor],
                    span_kind=spans[owner[cursor]]['kind'],native_text=source['text'],native_bbox=source.get('bbox'),
                    text=''.join(script_text(f) for f in fragments if f['kind'] == 'text'),
                    fragments=fragments, source_index=cursor, block=fragments[0]['block_index']))
                cursor += 1
            if not grouped:
                cursor += 1  # Empty page placeholder, preserved by qualification.
            section_markers,section_lines=_preidentified_sections(lines)
            for li, line in enumerate(lines):
                source_index = line['source_index']
                if source_index in stripped:
                    line['text'] = stripped[source_index]
                    if not line['text']:
                        section_lines.add(li)
                if source_index in recovered:
                    section_markers[li] = dict(line, **recovered[source_index]) | {'kind': 'section'}
                    section_lines.add(li)
            if withdrawn:
                excluded=_withdrawn_exclusions(page,lines)
                for li,line in enumerate(lines):
                    if li in section_markers:events.append(section_markers[li])
                    if li in section_lines:continue
                    if line['source_index'] in page_numbers:
                        issue('page_number_excluded','Pagination certaine exclue',blocking=False,
                              raw_sha256=raw_sha256,span_index=line['owner'],**page_numbers[line['source_index']])
                        continue
                    if li in excluded:
                        native=qualification['source_lines'][line['source_index']]
                        issue('withdrawn_ambiguous_content_excluded',
                            'Document non autorisé : contenu tabulaire, graphique ou ambigu écarté ; texte clair seulement',
                            blocking=False,raw_sha256=raw_sha256,page=view['page'],source_index=line['source_index'],
                            text=native['text'],native_bbox=list(native['bbox']) if native.get('bbox') else None,
                            policy=excluded[li])
                        continue
                    if not line['text'].strip():continue
                    # Preserve the existing paragraph assembler and typography trace.
                    fs=[f for f in line['fragments'] if f['kind']=='text' and _visible(f)]
                    if line['text']!=line['native_text'] and str(line['source_index']) not in cleaning:
                        issue('typography_normalized','Typographie source conservée',blocking=False,
                            raw_sha256=raw_sha256,page=view['page'],source_index=line['source_index'],
                            text=line['native_text'],native_bbox=list(line['native_bbox']) if line['native_bbox'] else None,
                            fragments=[dict(text=f['text'],script=f['script']) for f in line['fragments'] if f['kind']=='text'],
                            normalized_text=line['text'])
                    line['styled']=all(f.get('flags',0)&(2|16) for f in fs)
                    events.append(line)
                continue
            excluded_figures: set[int] = set()
            reviewed = [z for z in active_tables if z.page == view['page']]
            try:
                figure_boxes = _warning_boxes(page,lines,[],illustrated_only=True)
            except Exception as exc:
                issue('vector_audit_failed',str(exc),page=view['page']);figure_boxes=[]
            zones: list[dict] = []
            try:
                finder = page.find_tables(use_layout=False)
                if finder is None:
                    raise ValueError('Détecteur de tableaux sans résultat exploitable')
                detected = [t for t in finder.tables if not any(b.contains(pymupdf.Rect(t.bbox)*page.rotation_matrix) for b in figure_boxes)]
            except Exception as exc:
                issue('table_detection_failed', str(exc), page=view['page'])
                detected = []
            try:
                graphics=_vector_graphic_boxes(page,lines)
                ruled=_ruled_table_boxes(page,lines,graphics)
            except Exception as exc:
                issue('table_detection_failed','Audit des grilles : '+str(exc),page=view['page']);ruled=[];graphics=[]
            for z in reviewed:
                box = pymupdf.Rect(z.bbox)
                if not page.rect.contains(box):
                    issue('table_zone_invalid','Zone revue hors du cropbox affiché',page=view['page'])
                    continue
                zones.append(dict(box=box, review=z,
                    tables=[t for t in detected if box.contains(pymupdf.Rect(t.bbox)*page.rotation_matrix)]))
            for box in ruled:
                if any(b.intersects(box) for b in figure_boxes) or any(z['box'].intersects(box) for z in zones):continue
                zones.append(dict(box=box,review=None,tables=[]))
            for table in detected:
                box = pymupdf.Rect(table.bbox)*page.rotation_matrix
                if any(g.intersects(box) for g in graphics):
                    figure_boxes.append(box);continue
                if not _has_table_columns(box,lines):continue
                if any(z['review'] is not None and z['box'].intersects(box) for z in zones):continue
                overlaps=[z for z in zones if z['box'].intersects(box)]
                for zone in overlaps:box|=zone['box'];zones.remove(zone)
                zones.append(dict(box=box,review=None,tables=[table]))
            # Grids retain priority; weak text-column proposals must not turn
            # already-associated figure captions back into tables.
            try:
                associated=_automatic_figure_text(page,lines,[z['box'] for z in zones],graphics)
                graphic_text_boxes=[_box(f) for i in associated for f in lines[i]['fragments']
                                    if f['kind']=='text' and _visible(f)]
            except Exception as exc:
                issue('vector_audit_failed','Association avant détection des colonnes : '+str(exc),page=view['page'])
                graphic_text_boxes=[]
            image_boxes=[_box(f) for line in lines for f in line['fragments'] if _illustration(f)]
            try:
                columns=_column_table_boxes(page,lines,
                    graphics+figure_boxes+image_boxes+graphic_text_boxes)
                for box in columns:
                    # Sparse grids may separate a ruled header from its body.
                    # Join adjacent aligned proposals, never distant paragraphs.
                    for zone in list(zones):
                        old=zone['box']
                        gap=max(old.y0-box.y1,box.y0-old.y1,0)
                        horizontal=min(old.x1,box.x1)-max(old.x0,box.x0)
                        if (zone['box'].intersects(box) or zone['review'] is None and gap<=8) and horizontal>=min(old.width,box.width)*.8:
                            box|=old;zones.remove(zone)
                    zones.append(dict(box=box,review=None,tables=[]))
            except Exception as exc:
                issue('table_detection_failed','Alignements de colonnes : '+str(exc),page=view['page'])
            try:
                for box in _captioned_table_boxes(page, lines, graphics+figure_boxes+image_boxes):
                    overlaps = [zone for zone in zones if box.intersects(zone['box'])]
                    if any(zone['review'] is not None for zone in overlaps):
                        continue
                    for zone in overlaps:
                        zones.remove(zone)
                    zones.append(dict(box=box, review=None, tables=[], outer_frame=True))
            except Exception as exc:
                issue('table_detection_failed','Cadre des tableaux titrés : '+str(exc),page=view['page'])
            for zone in list(zones):
                if any(_illustration(f) and zone['box'].intersects(_box(f))
                       for line in lines for f in line['fragments']):
                    mixed=pymupdf.Rect(zone['box'])
                    for line in lines:
                        for f in line['fragments']:
                            if _illustration(f) and mixed.intersects(_box(f)):mixed|=_box(f)
                    figure_boxes.append(mixed);zones.remove(zone)
            zones=[z for z in zones if not any(b.intersects(z['box']) for b in figure_boxes)]
            for box in _formula_boxes(page,lines):
                if not any(b.intersects(box) for b in figure_boxes) and not any(z['box'].contains(box) for z in zones):
                    zones.append(dict(box=box,review=None,tables=[],formula=True))
            for zone in zones:
                table_box=pymupdf.Rect(zone['box'])
                if zone['review'] is not None and zone['tables']:
                    table_box=pymupdf.Rect(zone['tables'][0].bbox)*page.rotation_matrix
                    for table in zone['tables'][1:]:table_box|=pymupdf.Rect(table.bbox)*page.rotation_matrix
                zone['table_box']=table_box
                if zone['review'] is None:
                    zone['box']=_complete_table_notes(zone['box'],page,lines)
            # A numeric cell in a detected table is not a footer.
            if zones:
                for line in lines:
                    index = line['source_index']
                    if index in page_numbers and line.get('native_bbox'):
                        bounds = pymupdf.Rect(line['native_bbox']) * page.rotation_matrix
                        if any(zone['table_box'].intersects(bounds) for zone in zones):
                            del page_numbers[index]
            try:
                automatic_figures=_automatic_figure_text(page,lines,[z['box'] for z in zones],graphics)
            except Exception as exc:
                issue('vector_audit_failed','Association des annotations : '+str(exc),page=view['page'])
                automatic_figures={}
            for li,line in enumerate(lines):
                if any(b.contains(_box(f)) for b in figure_boxes for f in line['fragments'] if _visible(f)):
                    automatic_figures[li]='illustrated_structure'
            for li,policy in automatic_figures.items():
                if li in excluded_figures or lines[li]['source_index'] in page_numbers:continue
                excluded_figures.add(li);native=qualification['source_lines'][lines[li]['source_index']]
                issue('figure_content_excluded','Légende/annotation graphique exclue ; instructions autonomes conservées',
                    blocking=False,raw_sha256=raw_sha256,page=view['page'],source_index=lines[li]['source_index'],
                    text=native['text'],native_bbox=list(native['bbox']) if native.get('bbox') else None,policy=policy)
            administrative=_administrative_lines(lines)
            # Native raster figures are handled below; vector drawings are not
            # silently renamed table_image. Uncovered paths stay in RAW + audit.
            outside_vectors = []
            try:
                for drawing in page.get_drawings():
                    rect = drawing['rect'] * page.rotation_matrix
                    if not any(z['box'].contains(rect) for z in zones) and not any(b.contains(rect) for b in figure_boxes):
                        outside_vectors.append([float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1)])
            except Exception as exc:
                issue('vector_audit_failed', str(exc), page=view['page'])
            if outside_vectors:
                issue('vector_graphics_review', 'Tracés vectoriels hors zones de tableaux, à examiner dans le RAW',
                      page=view['page'], bboxes=outside_vectors)
            assigned: dict[int, int] = {}
            table_lines: set[int] = set()
            whole_table_lines: set[int] = set()
            anchors: dict[int, list[int]] = {}
            for zi, zone in enumerate(zones):
                box = zone['box']; z = zone['review']
                original_box=pymupdf.Rect(box)
                if not zone.get('formula'):
                    # Prefer the full visible line at a crossing over clipping a cell.
                    while True:
                        previous_box = pymupdf.Rect(box)
                        for line in lines:
                            fs=[f for f in line['fragments'] if _visible(f)]
                            if any(box.intersects(_ink_box(f,page)) for f in fs):
                                for f in fs:box|=_ink_box(f,page)
                        if not zone.get('outer_frame') or box == previous_box:
                            break
                if zone.get('outer_frame'):
                    # The complete frame owns its cells, including lines
                    # completed by expansion of the original border.
                    zone['table_box'] = pymupdf.Rect(box & page.rect)
                box &= page.rect
                if box != original_box:
                    issue('table_capture_expanded','Capture élargie aux fragments visibles traversant sa limite',page=view['page'],bbox=list(box),original_bbox=[original_box.x0,original_box.y0,original_box.x1,original_box.y1])
                if zone.get('formula'):
                    issue('formula_png','Formule bidimensionnelle destinée à une capture PNG sans reconstruction',blocking=False,page=view['page'],bbox=list(box))
                crossing = []
                selected = []
                for li, line in enumerate(lines):
                    if li in excluded_figures or line['source_index'] in page_numbers:continue
                    fs = [f for f in line['fragments'] if _visible(f)]
                    if not fs: continue
                    hits = [f for f in fs if box.intersects(_ink_box(f,page))]
                    if hits:
                        if len(hits) != len(fs) or not all(box.contains(_ink_box(f,page)) for f in fs):
                            crossing.append(line['source_index'])
                        else:
                            selected.append(li)
                table_box=zone['table_box']
                table_members=[li for li in selected if all(table_box.contains(_ink_box(f,page))
                    for f in lines[li]['fragments'] if _visible(f))]
                body=[li for li in table_members if li not in section_lines]
                anchor = min(body) if body else None
                if anchor is None:
                    issue('table_anchor_unresolved', 'Zone sans ancrage natif vérifiable', page=view['page'], bbox=list(box))
                    continue
                unit = lines[anchor]['owner']
                overlap = any(li in assigned for li in table_members)
                cross_units = any(lines[li]['owner'] != unit for li in table_members)
                if overlap or cross_units:
                    issue('table_scope_overlap', 'Zone chevauchante ou traversant une frontière documentaire', page=view['page'], bbox=list(box))
                    continue
                if crossing:
                    issue('table_crop_crossing', 'La zone coupe des fragments ; texte conservé hors capture',
                          page=view['page'], bbox=list(box), source_indices=crossing)
                table_lines.update(table_members)
                if zone.get('outer_frame'):
                    whole_table_lines.update(table_members)
                    if any(figure.intersects(box) for figure in figure_boxes):
                        issue('table_capture_failed','Cadre complet en conflit avec une figure exclue',
                              page=view['page'],bbox=list(box))
                        continue
                    if crossing:
                        continue
                if z is None or not z.notes_complete:
                    issue('table_zone_review_required', 'Capture candidate sans revue indépendante des notes ; PNG conservé', blocking=False, page=view['page'], bbox=list(box))
                table_event: dict = dict(kind='table', page=view['page'], owner=unit, span_kind=spans[unit]['kind'], zone=zone, text_rows=None,
                                   image_path=None, complete=not bool(crossing))
                try:
                    path, sha = _capture(page, box, image_root)
                    png=path.read_bytes()
                    png_dimensions(png)
                    if hashlib.sha256(png).hexdigest()!=sha:
                        raise ValueError('SHA PNG différent après capture')
                    table_event['image_path'] = str(path.resolve())
                    result.image_sha256[str(path.resolve())] = sha
                    result.captures.append(dict(page=view['page'], bbox=list(box), span_index=unit,
                        raw_sha256=raw_sha256, image_path=str(path.resolve()), image_sha256=sha,
                        reviewer=z.reviewer if z else None, evidence=z.evidence if z else None,
                        source_indices=[lines[li]['source_index'] for li in selected],
                        table_bbox=list(table_box),
                        table_source_indices=[lines[li]['source_index'] for li in table_members],
                        complete=table_event['complete'],notes_reviewed=bool(z and z.notes_complete), expected_section=z.section if z else None))
                except (OSError, ValueError, RuntimeError) as exc:
                    table_event['complete'] = False
                    issue('table_capture_failed', str(exc), page=view['page'], bbox=list(box))
                # EMA tables remain PNG, including explicit 4.8 grids. No cell interpretation.
                if table_event['image_path'] is None:
                    table_event['complete'] = False
                else:
                    for li in table_members:
                        assigned[li] = zi
                anchors.setdefault(anchor, []).append(zi)
                zone['event'] = table_event
                zone['anchor'] = anchor
            # Detect backtracks before emitting text so the preceding line can
            # be included in the same capture. A group never crosses a heading.
            try:
                captioned_vectors = _captioned_vector_regions(page, lines)
            except Exception as exc:
                captioned_vectors = []
                issue('vector_audit_failed', 'Localisation des figures titrées : '+str(exc), page=view['page'])
            ambiguous_lines = _ambiguous_graphic_lines(
                lines, graphics+figure_boxes+image_boxes+captioned_vectors,
                [z['box'] for z in zones if not z.get('formula')],
            )
            excluded_order: set[int] = set()
            order_groups: list[tuple[int, int]] = []
            preceding: list[tuple[int, int, float]] = []
            for li, line in enumerate(lines):
                if li in section_lines:
                    preceding.clear()
                    continue
                if li in assigned or li in excluded_figures or li in administrative or li in table_lines:
                    continue
                fragments = [f for f in line['fragments'] if f['kind']=='text' and _visible(f)]
                if not fragments:
                    continue
                y = _order_position(fragments)
                if line['source_index'] in page_numbers or y is None:
                    continue
                if preceding and preceding[-1][1] != line['owner']:
                    preceding.clear()
                while preceding and y < preceding[-1][2]-5:
                    prev_index = preceding[-1][0]
                    if li in ambiguous_lines:
                        excluded_order.add(li)
                        if prev_index in ambiguous_lines:
                            excluded_order.add(prev_index)
                            preceding.pop()
                        break
                    if prev_index in ambiguous_lines:
                        excluded_order.add(prev_index)
                        preceding.pop()
                        continue
                    if order_groups and order_groups[-1][1] == prev_index:
                        order_groups[-1] = (order_groups[-1][0], li)
                    else:
                        order_groups.append((prev_index, li))
                    break
                if li not in excluded_order:
                    preceding.append((li, line['owner'], y))
            for li in sorted(excluded_order):
                line = lines[li]
                issue('native_order_graphic_text_excluded',
                      'Fragment isolé et ambigu près d’une figure ou d’un tableau exclu du flux textuel',
                      blocking=False, raw_sha256=raw_sha256, page=view['page'], span_index=line['owner'],
                      source_index=line['source_index'], native_bbox=line['native_bbox'], text=line['native_text'])
            excluded_figures.update(excluded_order)

            emission_order = list(range(len(lines)))
            if order_groups and not zones and not section_markers:
                visible = [i for i, line in enumerate(lines) if line['text'].strip()
                           and line['source_index'] not in page_numbers and i not in excluded_figures]
                if len({lines[i]['owner'] for i in visible}) == 1:
                    reordered = _simple_visual_order(page, lines, visible)
                    if reordered is not None:
                        visible_set = set(visible)
                        sequence = iter(reordered)
                        emission_order = [next(sequence) if i in visible_set else i for i in emission_order]
                        order_groups.clear()
                        issue('native_order_sorted', 'Ordre visuel rétabli sur une page textuelle',
                              blocking=False, page=view['page'],
                              source_indices=[lines[i]['source_index'] for i in reordered])

            paragraph_starts = {}
            if order_groups:
                paragraph_starts = {index: group[0] for group in _text_groups(lines)
                                    for index in group}

            order_images: dict[int, dict] = {}
            order_lines: set[int] = set()
            for start, end in order_groups:
                if any(i in whole_table_lines for i in range(start, end+1)):
                    continue
                touched = {assigned[i] for i in range(start, end+1) if i in assigned
                           and not zones[assigned[i]].get('replaced_by_order_capture')}
                first = paragraph_starts.get(start, start)
                if first < start and all(
                    i not in section_lines and i not in excluded_figures and i not in assigned
                    and i not in administrative and i not in table_lines
                    and lines[i]['owner']==lines[start]['owner']
                    and lines[i]['source_index'] not in page_numbers
                    for i in range(first,start)
                ):
                    start = first
                eligible = [i for i in range(start, end+1)
                            if lines[i]['text'].strip() and i not in excluded_figures and i not in order_lines
                            and lines[i]['source_index'] not in page_numbers]
                members = eligible
                if start not in members or end not in members:
                    continue
                box = pymupdf.Rect()
                for i in members:
                    for fragment in lines[i]['fragments']:
                        if fragment['kind']=='text' and _visible(fragment):
                            box |= _ink_box(fragment,page)
                prior_captures = []
                for zi in touched:
                    image_path = zones[zi]['event']['image_path']
                    prior = next(c for c in result.captures if c['page']==view['page']
                                 and c['image_path']==image_path)
                    prior_captures.append(prior)
                    box |= pymupdf.Rect(prior['bbox'])
                if touched:
                    # Include adjacent header lines above the detected cells.
                    for i in range(start-1, -1, -1):
                        line = lines[i]
                        if i in section_lines or line['owner'] != lines[start]['owner']:
                            break
                        if not line['text'].strip():
                            continue
                        if i in excluded_figures or line['source_index'] in page_numbers:
                            break
                        if not line.get('native_bbox'):
                            break
                        bounds = pymupdf.Rect(line['native_bbox'])
                        if bounds.is_empty or bounds.x0 < box.x0-25 or bounds.x1 > box.x1+25:
                            break
                        if not 0 <= box.y0-bounds.y0 <= max(18, bounds.height*1.6):
                            break
                        box |= bounds
                        members.insert(0,i)
                    # Join complete fragments on the same visual rows as the
                    # captured cells, including labels to their left.
                    cell_indices = [i for i, zi in assigned.items() if zi in touched]
                    cell_tops = [lines[i]['native_bbox'][1] for i in cell_indices
                                 if lines[i].get('native_bbox')]
                    header_band = pymupdf.Rect(box)
                    for i, line in enumerate(lines):
                        if (i in section_lines or i in excluded_figures or i in assigned or i in order_lines
                                or line['owner'] != lines[start]['owner'] or not line['text'].strip()
                                or line['source_index'] in page_numbers or not line.get('native_bbox')):
                            continue
                        bounds = pymupdf.Rect(line['native_bbox'])
                        if (bounds.y0 >= header_band.y0-2 and bounds.y1 <= header_band.y1+2
                                and (bounds.intersects(header_band)
                                     or any(abs(bounds.y0-y)<=3 for y in cell_tops))):
                            box |= bounds
                            members.append(i)
                members = sorted(set(members))
                indices = [lines[i]['source_index'] for i in members]
                unit = lines[start]['owner']
                try:
                    path, sha = _capture(page, box, image_root)
                    png = path.read_bytes()
                    png_dimensions(png)
                    if hashlib.sha256(png).hexdigest() != sha:
                        raise ValueError('SHA PNG différent après capture')
                except (OSError, ValueError, RuntimeError) as exc:
                    issue('native_order_review', f'Ordre natif incertain ; capture indisponible : {exc}',
                          page=view['page'],span_index=unit,source_index=indices[-1],
                          previous_source_index=indices[0],
                          baseline=_order_position([f for f in lines[end]['fragments'] if f['kind']=='text' and _visible(f)]),
                          previous_baseline=_order_position([f for f in lines[start]['fragments'] if f['kind']=='text' and _visible(f)]))
                    continue
                image_path = str(path.resolve())
                result.image_sha256[image_path] = sha
                prior_indices = {i for capture in prior_captures for i in capture['source_indices']}
                indices = sorted(set(indices) | prior_indices)
                for zi in touched:
                    zones[zi]['replaced_by_order_capture'] = True
                for prior in prior_captures:
                    result.captures.remove(prior)
                    old_path = prior['image_path']
                    if old_path != image_path and not any(c['image_path']==old_path for c in result.captures):
                        result.image_sha256.pop(old_path,None)
                result.captures.append(dict(page=view['page'], bbox=list(box), span_index=unit,
                    raw_sha256=raw_sha256, image_path=image_path, image_sha256=sha,
                    reviewer=None, evidence='native_order', source_indices=indices,
                    complete=True, notes_reviewed=False, expected_section=None))
                event = dict(kind='order_image', owner=unit, span_kind=lines[start]['span_kind'],
                             image_path=image_path, page=view['page'])
                if len(touched) == 1:
                    event = zones[next(iter(touched))]['event'] | {'image_path': image_path}
                order_images[members[0]] = event
                order_lines.update(members)
                issue('native_order_captured', 'Ordre natif incertain ; zone restituée en PNG',
                      blocking=False,page=view['page'],span_index=unit,source_indices=indices,
                      image_path=image_path)
            emitted = set()
            previous_y: dict[str, float] = {}
            previous_index: dict[str,int] = {}
            for li in emission_order:
                line = lines[li]
                unit = line['owner']
                if li in section_markers:
                    events.append(section_markers[li])
                    previous_y.pop(unit, None); previous_index.pop(unit, None)
                if li in order_images:events.append(order_images[li])
                if li in order_lines:
                    previous_y.pop(unit, None);previous_index.pop(unit, None)
                    continue
                for zi in anchors.get(li, []):
                    if zi not in emitted and not zones[zi].get('replaced_by_order_capture'):
                        events.append(zones[zi]['event']); emitted.add(zi)
                if li in section_lines or li in assigned or li in excluded_figures:
                    continue
                # Raster fragments already covered by a table stay in its PNG.
                # Other figures are excluded individually, never nearby prose.
                for f in line['fragments']:
                    if f['kind']!='text':
                        native=qualification['source_lines'][line['source_index']]
                        code=('table_nontext_raw_only' if li in table_lines else
                              'figure_fragment_excluded' if line['text'].strip() else 'figure_content_excluded')
                        issue(code,'Fragment non textuel conservé dans le RAW ; texte environnant conservé',
                            blocking=False,raw_sha256=raw_sha256,page=view['page'],source_index=line['source_index'],
                            text=native['text'],native_bbox=list(native['bbox']) if native.get('bbox') else None,
                            fragment_locator=f['locator'],policy='table_capture_unavailable' if li in table_lines else 'native_nontext_outside_table')
                fs = [f for f in line['fragments'] if f['kind']=='text' and _visible(f)]
                if not fs: continue
                exclusion=page_numbers.get(line['source_index'])
                if exclusion is not None:
                    issue('page_number_excluded', 'Numéro de page isolé exclu selon sa position en marge basse',
                        blocking=False,raw_sha256=raw_sha256,span_index=unit,**exclusion)
                    continue
                order_y=_order_position(fs)
                if li in administrative or li in table_lines:
                    issue('administrative_content' if li in administrative else 'table_text_fallback',
                        'Texte conservé hors contrôle d’ordre médical',blocking=False,
                        page=view['page'],span_index=unit,source_index=line['source_index'])
                elif order_y is None:
                    issue('native_order_layout','Texte orienté conservé hors comparaison verticale des paragraphes',blocking=False,
                        page=view['page'],span_index=unit,source_index=line['source_index'])
                elif order_y < previous_y.get(unit, order_y)-5:
                    issue('native_order_review', 'Retour vertical dans la séquence native ; ordre médical non inféré',
                        page=view['page'], span_index=unit, source_index=line['source_index'],
                        previous_source_index=previous_index.get(unit),baseline=order_y,previous_baseline=previous_y[unit])
                if order_y is not None and li not in administrative and li not in table_lines:
                    previous_y[unit] = order_y;previous_index[unit]=line['source_index']
                if (line['text']!=line['native_text'] and str(line['source_index']) not in cleaning
                        and line['source_index'] not in stripped):
                    issue('typography_normalized','Exposants source représentés selon la convention typographique commune',blocking=False,
                        raw_sha256=raw_sha256,page=view['page'],source_index=line['source_index'],
                        text=line['native_text'],native_bbox=list(line['native_bbox']) if line['native_bbox'] else None,
                        fragments=[dict(text=f['text'],script=f['script']) for f in line['fragments'] if f['kind']=='text'],normalized_text=line['text'])
                if line['text'].strip():
                    line['styled'] = line['source_index'] not in stripped and all(
                        f.get('flags', 0) & (2 | 16) for f in fs)
                    events.append(line)
        result.manifest = reader.manifest
    if cursor != len(qualification['source_lines']):
        raise ValueError('Couverture des lignes de qualification incomplète')
    records = catalogue_documents(qualification)
    if not records:
        raise ValueError('No catalogue CIS to receive PDF content')
    first = records[0]
    shared = EmaDocument(**first, raw_path=qualification['raw_path'],
        cis_associations=[r['cis'] for r in records],status_assertions=status_assertions(qualification,first['cis']))
    _assemble(shared, events, result, source_sections=source_section_numbers(qualification), headings_preidentified=True)
    for record in records:
        statuses = status_assertions(qualification,record['cis'])
        # Projection/table extraction performed once, before per-CIS copies.
        result.documents.append(EmaDocument(**record, raw_path=qualification['raw_path'],
            cis_associations=[r['cis'] for r in records], status_assertions=statuses,
            sections=[s.model_copy(deep=True) for s in shared.sections]))
    result.manifest = dict(primitive_reader=result.manifest, qualification=qualification,
        projection_revision=REVISION, code_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        review=asdict(review), source_line_count=cursor,
        parameters=dict(table_strategy='lines+text-columns', use_layout=False, png_scale=2.0),
        medical_fidelity='not_evaluated', publication='not_performed')
    return result


def _assemble(document: EmaDocument, events: list[dict], result: Projection, *, source_sections: set[str] | None = None, headings_preidentified: bool = False) -> None:
    if any('recovery_code' in event for event in events):
        expanded = []
        for event in events:
            if 'recovery_code' in event:
                number, _ = event['section_heading']
                result.diagnostics.append(dict(code=event['recovery_code'], blocking=False, section=number,
                    page=event['page'], source_index=event.get('source_index'),
                    number_source_index=event['number_index'], source_number=event['source_number'],
                    message='Rubrique rattachée à partir du numéro, du titre et de la séquence source'))
                if event['before']:
                    expanded.append(dict(event, kind='line', text=event['before'], styled=False))
            expanded.append(event)
            if event.get('after'):
                expanded.append(dict(event, kind='line', text=event['after'], styled=False))
        events = expanded
    section = None
    previous = None
    span = None
    scope = 'rcp'
    i = 0
    while i < len(events):
        event = events[i]
        current_span = event.get('owner', 0)
        if span != current_span:
            span = current_span
            scope = event.get('span_kind', 'rcp')
            section = None
            previous = None
        found = ((*event['section_heading'],1) if event['kind']=='section'
                 else None if headings_preidentified else section_heading(events, i)) if scope == 'rcp' else None
        if found:
            number, title, used = found
            punctuation=re.match(r'^\s*'+re.escape(number)+r'([.)])',event['text'])
            if punctuation and 'source_index' in event:
                result.diagnostics.append(dict(code='heading_punctuation_normalized',blocking=False,
                    message='Ponctuation du repère de rubrique remplacée par la structure JSON',
                    page=event['page'],source_index=event['source_index'],text=event.get('native_text',event['text']),
                    native_bbox=list(event['native_bbox']) if event.get('native_bbox') else None,
                    input_text=event['text'],normalized_text=event['text'][:punctuation.start(1)]+event['text'][punctuation.end(1):]))
            section = Section(number=number, title=title)
            document.sections.append(section)
            previous = None; i += used
            continue
        if section is None:
            section = Section(number=None, title={'rcp':'RCP', 'notice':'Notice', 'annex':'Annexes',
                'other':'Étiquetage', 'undetermined':'Contenu non qualifié'}[scope])
            document.sections.append(section)
        if event['kind'] == 'order_image':
            section.content.append(TableImage(image_path=event['image_path']))
            previous = None
        elif event['kind'] == 'table':
            zone = event['zone']['review']
            if zone and (scope != 'rcp' or zone.section != section.number):
                result.diagnostics.append(dict(code='table_section_mismatch', blocking=False,
                    page=event['page'], section=section.number, message='Rubrique réelle différente de la zone revue'))
            if event['text_rows'] is not None and scope == 'rcp' and section.number == '4.8':
                section.content.extend(Text(text=t) for t in event['text_rows'])
            else:
                if event['image_path'] is not None:
                    section.content.append(TableImage(image_path=event['image_path']))
                if section.number == '4.8':
                    result.diagnostics.append(dict(code='adverse_fallback', blocking=False,
                        page=event['page'], section='4.8',
                        image_path=event['image_path'],
                        content_index=len(section.content)-1 if event['image_path'] else None, section_index=len(document.sections)-1,
                        message=(event.get('fallback_reason', 'Associations catégorie/effet/fréquence non vérifiées ; PNG conservé')
                                 if event['image_path'] else 'Capture PNG indisponible ; texte natif extractible conservé')))
            previous = None
        else:
            text = event['text'].strip()
            if event.get('page_number_candidate'):
                # Retain unresolved footer text without contaminating a dose or
                # joining the following source line onto the page number.
                section.content.append(Text(text=text))
                previous = None
                i += 1
                continue
            heading = (event.get('styled') and len(text) < 120
                       or scope != 'rcp' and bool(re.match(r'^\d+[.)]\s+', text)))
            # Retain native line spacing inside a block. Cross-page continuation
            # is explicit whitespace joining, never hyphen/word/medical repair.
            last = section.content[-1] if section.content else None
            continuation = (previous is not None and isinstance(last, Text)
                and not re.fullmatch(r'[•●○◦∙·‣⁃\uf0b7]', text)
                and (_inline_bullet(previous, event)
                     or previous['page'] == event['page'] and previous['block'] == event['block']
                     or previous['page']+1 == event['page'] and not last.text.endswith(('.', '!', '?', ':', ';'))
                     and bool(re.match(r'[a-zà-ÿ0-9]', text))))
            if continuation and not heading and isinstance(last, Text):
                last.text += ' '+text
            else:
                section.content.append(Heading(text=text) if heading else Text(text=text))
            previous = event
        i += 1
    for anomaly in ema_structure_issues(document,source_sections=source_sections):
        result.diagnostics.append(dict(code=anomaly.code, message=anomaly.message,
            blocking=anomaly.blocking, section=anomaly.section))



def ema_structure_issues(document: EmaDocument | Document, *, source_sections: set[str] | None = None):
    """Validate clinical sections separately from Notice/other source contexts.

    A repeated section 1 may describe another source form but never creates a
    document identity. The clinical checks are preserved within each sequence.
    """
    from .rcp_sections import Anomaly
    issues = []
    group = []
    known = {'RCP', 'Notice', 'Annexes', 'Étiquetage', 'Contenu non qualifié'}
    for section in document.sections:
        restart = bool(group and (section.number == '1' or
                       section.number == '2' and group[-1].number in {'10','11','12'}))
        if section.number is None or restart:
            if group:
                issues.extend(structure_issues(document.model_copy(update={'sections': group})))
                group = []
        if section.number is None:
            if section.title not in known:
                issues.append(Anomaly('unassigned_content','Contexte documentaire inconnu'))
            for index,item in enumerate(section.content):
                if isinstance(item,(Text,Heading)) and not item.text.strip():
                    issues.append(Anomaly('empty_text','Bloc textuel vide',None,index))
        else:
            group.append(section)
    if group:
        issues.extend(structure_issues(document.model_copy(update={'sections': group})))
    if source_sections is not None:
        issues=[(Anomaly(i.code,'Rubrique absente de la source clinique ; aucune rubrique inventée',i.section,i.content_index,False)
                 if i.code=='missing_section' and i.section not in source_sections else i) for i in issues]
    withdrawn=any(any(word in folded(s.value or '') for word in ('retire','abroge','nestplusautorise'))
                  for s in document.status_assertions if s.context=='authorization_status')
    if withdrawn:
        issues=[Anomaly(i.code,i.message,i.section,i.content_index,False)
                if i.code in {'missing_section','duplicate_section','section_order'} else i for i in issues]
    return issues
