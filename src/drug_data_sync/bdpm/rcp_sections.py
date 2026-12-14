"""Direct local BDPM HTML -> readable sections (MEDIS-28).

No MEDIS-16/26 document model, reconstruction stage, network or medical admission.
Source positions exist only while parsing, to check coverage and render tables.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
from pathlib import Path
import re
from typing import Annotated, Literal, Protocol
import unicodedata

from bs4 import BeautifulSoup, Comment, Tag
from bs4.element import NavigableString, PageElement
from pydantic import BaseModel, ConfigDict, Field

from .rcp_html_render import SOURCE_IMAGE_TAGS, TableLocation, capture_tables, publish_png
from .rcp_normalization import _decode_html

REVISION = 'bdpm-readable-sections-v3'


class Model(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class Text(Model):
    type: Literal['text'] = 'text'
    text: str


class Heading(Model):
    type: Literal['heading'] = 'heading'
    text: str


class TableImage(Model):
    type: Literal['table_image'] = 'table_image'
    image_path: str | None = None  # Null only in an editable, rejected extraction.


Content = Annotated[Text | Heading | TableImage, Field(discriminator='type')]


class Section(Model):
    number: str | None
    title: str
    content: list[Content] = Field(default_factory=list)


class MedicineStatus(Model):
    cis: str
    source: str
    context: str
    value: str | None
    snapshot_id: str


class Document(Model):
    document_id: str = Field(pattern=r'^BDPM-RCP-\d{8}$')
    document_type: Literal['RCP'] = 'RCP'
    source: Literal['BDPM'] = 'BDPM'
    cis: str = Field(pattern=r'^\d{8}$')
    source_url: str
    raw_path: str
    source_edition: str | None = None
    status_assertions: list[MedicineStatus] = Field(default_factory=list)
    sections: list[Section] = Field(default_factory=list)


@dataclass(frozen=True)
class Anomaly:
    code: str
    message: str
    section: str | None = None
    content_index: int | None = None
    blocking: bool = True


@dataclass
class Extraction:
    document: Document
    anomalies: list[Anomaly] = field(default_factory=list)
    image_sha256: dict[str, str] = field(default_factory=dict)
    metrics: dict[str, int] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return not any(a.blocking for a in self.anomalies)


# Regulatory sections; 4/5/6 are optional enclosing headings, 11/12 are
# radiopharmaceutical extensions. Subheadings such as 4.2.1 remain headings.
REQUIRED = ['1','2','3',*[f'4.{i}' for i in range(1,10)],
            *[f'5.{i}' for i in range(1,4)],*[f'6.{i}' for i in range(1,7)],'7','8','9','10']
KNOWN = set(REQUIRED) | {'4','5','6','11','12'}
SIGNALS = {'1':'denomination','2':'composition','3':'formepharmaceutique','4':'donneescliniques',
           '4.1':'indications','4.2':'posologie','4.3':'contreindications','4.4':'misesengarde',
           '4.5':'interactions','4.6':'fertilite','4.7':'effets','4.8':'effetsindesirables',
           '4.9':'surdosage','5':'proprietespharmacologiques','5.1':'proprietespharmacodynamiques',
           '5.2':'proprietespharmacocinetiques','5.3':'donneesdesecurite','6':'donneespharmaceutiques',
           '6.1':'listedesexcipients','6.2':'incompatibilites','6.3':'dureedeconservation',
           '6.4':'precautions','6.5':'nature','6.6':'precautions','7':'titulaire','8':'numero',
           '9':'datedepremiere','10':'datedemise','11':'dosimetrie','12':'instructions'}
NUMBER = re.compile(r'^\s*(\d{1,2}(?:\.\d{1,2})*)[.)]?\s+(.+)', re.S)
IGNORED = {'script','style','template','noscript','nav','button','meta','title','link'}
BLOCKS = {'p','h1','h2','h3','h4','h5','h6','li','dt','dd','pre','blockquote'}


def folded(text: str) -> str:
    return ''.join(c for c in unicodedata.normalize('NFD',text.casefold()) if c.isalnum() and not unicodedata.combining(c))


def ignored(node: PageElement) -> bool:
    return isinstance(node,Comment) or (isinstance(node,Tag) and (
        node.name in IGNORED or node.get('role')=='tooltip' or
        bool(set(node.get_attribute_list('class')) & {'print-div','fr-tooltip','lien-retour-hautdepage'})))


def text_of(node: PageElement, consumed: set[int] | None = None) -> str:
    if ignored(node):return ''
    if isinstance(node,NavigableString):
        if consumed is not None:consumed.add(id(node))
        return str(node)
    if not isinstance(node,Tag):return ''
    if node.name=='br':return '\n'
    value=''.join(text_of(child,consumed) for child in node.contents)
    # Script typography is retained explicitly in the plain-text contract.
    if node.name=='sup':
        mapping=str.maketrans('0123456789+-=()','⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾')
        return value.translate(mapping) if value and all(c in '0123456789+-=()' for c in value) else '^{'+value+'}'
    if node.name=='sub':
        mapping=str.maketrans('0123456789+-=()','₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎')
        return value.translate(mapping) if value and all(c in '0123456789+-=()' for c in value) else '_{'+value+'}'
    return value


def section_heading(node: Tag) -> tuple[str,str] | None:
    match=NUMBER.match(text_of(node))
    if not match or match[1] not in KNOWN:return None
    number, title = match[1], match[2].strip()
    expected = f'AmmAnnexeTitre{len(number.split("."))}'
    # Use the nearest explicitly styled element. A nested title must not
    # inherit the regulatory level of an enclosing block.
    for tag in (node, *node.find_all(['span', 'b', 'strong']), *node.parents):
        if not isinstance(tag, Tag) or tag.get('id') == 'tabpanel-rcp-panel':
            break
        levels = {c for c in tag.get_attribute_list('class') if re.fullmatch(r'AmmAnnexeTitre[0-9]+', c)}
        if levels:
            return (number, title) if levels == {expected} and any(c.isalpha() for c in title) else None
    if node.name == 'p' and 'AmmCorpsTexte' in node.get_attribute_list('class') and (
            folded(title).startswith(SIGNALS[number])):
        for anchor in node.find_all('a', attrs={'name': re.compile(r'^_Toc\d+$', re.I)}):
            anchor_heading = NUMBER.match(text_of(anchor))
            if anchor_heading and anchor_heading[1] == number:
                return number, title
    return None


def adverse_text(table: Tag) -> list[str]:
    """Read explicit cell relationships directly from DOM; reject whole ambiguity.

    Returned strings are the final content, not an intermediate medical JSON.
    """
    if table.find(['table','sup','sub','math','object','iframe','canvas','audio','video']) or table.select('a[href]'):
        raise ValueError('Tableau imbriqué, illustré ou avec renvois/exposants : associations non garanties')
    rows=[row for row in table.find_all('tr') if row.find_parent('table') is table]
    grid: dict[tuple[int,int],Tag]={}
    for r,row in enumerate(rows):
        c=0
        for cell in row.find_all(['td','th'],recursive=False):
            while (r,c) in grid:c+=1
            try:rs=int(str(cell.get('rowspan','1')));cs=int(str(cell.get('colspan','1')))
            except ValueError:raise ValueError('Fusion non numérique') from None
            if rs<1 or cs!=1 or r+rs>len(rows):raise ValueError('Fusion/notes non prises en charge')
            for rr in range(r,r+rs):
                if (rr,c) in grid:raise ValueError('Cellules chevauchantes')
                grid[rr,c]=cell
            c+=1
    if not grid:raise ValueError('Tableau vide')
    columns=max(c for _,c in grid)+1
    if columns>100 or len(grid)!=len(rows)*columns:raise ValueError('Grille incomplète ou trop large')
    def value(cell: Tag) -> str:
        paragraphs=cell.find_all(['p','li'])
        return '\n'.join(text_of(p).strip() for p in paragraphs).strip() if paragraphs else text_of(cell).strip()
    if any(re.sub(r'\s+','',value(cell))!=re.sub(r'\s+','',text_of(cell)) for cell in grid.values()):
        raise ValueError('Texte hors paragraphes de cellule non représenté')
    labels=[value(grid[0,c]) for c in range(columns)]
    cat=[c for c,label in enumerate(labels) if any(s in folded(label) for s in ('systemedorganes','systemesdorganes','categorie'))]
    if len(cat)!=1:raise ValueError('Catégorie non explicite')
    category=cat[0]
    effects=[c for c,label in enumerate(labels) if folded(label) in ('effetindesirable','effetsindesirables')]
    frequencies=[c for c,label in enumerate(labels) if folded(label)=='frequence']
    def frequency(label: str) -> bool:
        plain=''.join(c for c in unicodedata.normalize('NFD',label.casefold()) if not unicodedata.combining(c)).replace(' ','').replace('\n','')
        return bool(re.match(r'^(tresfrequent|peufrequent|frequent|tresrare|rare|frequenceindeterminee)(?![a-z])',plain))
    rowwise=columns==3 and len(effects)==len(frequencies)==1
    columnwise=all(c==category or frequency(label) for c,label in enumerate(labels))
    if not rowwise and not columnwise:raise ValueError('Disposition non explicite')
    if any(int(str(cell.get('rowspan','1')))!=1 and c!=category for (r,c),cell in grid.items()):
        raise ValueError('Fusion hors catégorie')
    if any(int(str(grid[0,c].get('rowspan','1')))!=1 for c in range(columns)):
        raise ValueError('En-têtes fusionnés')
    if any(re.search(r'(^|\n)\s*(?:[*†‡]|\d+[.)]\s|notes?\s*:|remarques?\s*:)',value(cell),re.I) for cell in grid.values()):
        raise ValueError('Notes internes non rattachées')
    groups: dict[str,list[str]]={}
    for r in range(1,len(rows)):
        label=value(grid[r,category])
        if not label:raise ValueError('Catégorie vide, aucune propagation implicite')
        pairs=[(grid[r,effects[0]],grid[r,frequencies[0]])] if rowwise else [(grid[r,c],grid[0,c]) for c in range(columns) if c!=category]
        for effect,freq in pairs:
            e,f=value(effect),value(freq)
            if not e:
                if rowwise:raise ValueError('Effet vide')
                continue
            if not frequency(f):raise ValueError('Fréquence non explicite')
            groups.setdefault(label,[]).append(f'Effet indésirable : {e}\nFréquence : {f}')
    if not groups:raise ValueError('Aucune association explicite')
    # Do not discard captions or loose text that the recognized grid cannot own.
    if table.find('caption') or any(str(n).strip() and not any(p.name in {'td','th'} for p in n.parents)
                                  for n in table.find_all(string=True)):
        raise ValueError('Légende ou texte extérieur aux cellules à préserver')
    return ['Catégorie : '+label+'\n\n'+'\n\n'.join(items) for label,items in groups.items()]


class SectionDocument(Protocol):
    sections: list[Section]


def structure_issues(document: SectionDocument) -> list[Anomaly]:
    issues=[];numbers=[s.number for s in document.sections]
    for number in REQUIRED:
        if number not in numbers:issues.append(Anomaly('missing_section',f'Rubrique obligatoire {number} absente',number))
    recognized=[n for n in numbers if n is not None]
    if len(set(recognized))!=len(recognized):issues.append(Anomaly('duplicate_section','Rubrique numérotée répétée'))
    if recognized!=sorted(recognized,key=lambda n:tuple(int(x) for x in n.split('.'))):
        issues.append(Anomaly('section_order','Ordre réglementaire incohérent'))
    for position,section in enumerate(document.sections):
        preamble = (position == 0 and section.title == 'Préambule'
                    and numbers[1:2] == ['1'])
        if section.number is None and not preamble:issues.append(Anomaly('unassigned_content','Contenu sans rubrique identifiée'))
        for index,item in enumerate(section.content):
            if isinstance(item,(Text,Heading)) and not item.text.strip():
                issues.append(Anomaly('empty_text','Bloc textuel vide',section.number,index))
    return issues


def extract_sections(raw: bytes, *, cis: str, source_url: str, raw_path: str,
                     image_root: Path, statuses: list[MedicineStatus] | None = None,
                     max_workers: int = 2) -> Extraction:
    document=Document(document_id='BDPM-RCP-'+cis,cis=cis,source_url=source_url,
                      raw_path=raw_path,status_assertions=statuses or [])
    result=Extraction(document)
    soup=BeautifulSoup(_decode_html(raw),'html5lib')
    mains=soup.select('main#content[role="main"]');panels=soup.find_all(id='tabpanel-rcp-panel')
    if len(mains)!=1 or len(panels)!=1 or mains[0] not in panels[0].parents:
        result.anomalies.append(Anomaly('unsafe_boundary','Panneau RCP unique dans main requis'))
        return result
    panel=panels[0];sha=hashlib.sha256(raw).hexdigest();positions={};consumed: set[int]=set()
    def index(node: PageElement,path: list[int]) -> None:
        positions[id(node)]=path
        if isinstance(node,Tag):
            for i,child in enumerate(node.contents):index(child,path+[i])
    index(panel,[])
    # Keep locator paths relative to the original DOM used by the renderer.
    for image in panel.find_all(SOURCE_IMAGE_TAGS):
        image.decompose()
    pending=[];current: Section | None=None
    def section() -> Section:
        nonlocal current
        if current is None:
            current=Section(number=None,title='');document.sections.append(current)
        return current
    def emit(node: PageElement,heading: bool=False) -> None:
        value=text_of(node,consumed).strip()
        if value:section().content.append(Heading(text=value) if heading else Text(text=value))
        if isinstance(node,Tag) and node.find(['math','object','iframe','canvas']):
            result.anomalies.append(Anomaly('nontext_content','Contenu non textuel hors tableau à transcrire',section().number,len(section().content)-1))
    def table(node: Tag) -> None:
        s=section()
        if s.number=='4.8':
            try:
                values=adverse_text(node)
                s.content.extend(Text(text=v) for v in values)
                text_of(node,consumed)
                return
            except ValueError as exc:
                # Unconverted 4.8 tables remain usable as images. Capture and
                # image-integrity checks independently block missing/bad PNGs.
                result.anomalies.append(Anomaly('adverse_fallback',str(exc),s.number,len(s.content),False))
        slot=TableImage();s.content.append(slot)
        pending.append((TableLocation(sha,'tabpanel-rcp-panel',positions[id(node)]),s,slot,len(s.content)-1))
        text_of(node,consumed)
        for nested in node.find_all('table'):
            # Each distinct nested table gets its own reference, without recursion duplicates.
            slot=TableImage();s.content.append(slot)
            pending.append((TableLocation(sha,'tabpanel-rcp-panel',positions[id(nested)]),s,slot,len(s.content)-1))
    def visit(node: PageElement) -> None:
        nonlocal current
        if ignored(node):return
        if isinstance(node,NavigableString):
            if node.strip():emit(node)
            return
        if not isinstance(node,Tag):return
        if node.name=='table':table(node);return
        if 'DateNotif' in node.get_attribute_list('class'):
            document.source_edition=text_of(node,consumed).strip();return
        is_block=node.name in BLOCKS
        leaf_title=node.name in {'div','span'} and any('titre' in c.lower() for c in node.get_attribute_list('class')) and node.find(['p','div','table']) is None
        if is_block or leaf_title:
            found=section_heading(node)
            if found:
                text_of(node,consumed);current=Section(number=found[0],title=found[1]);document.sections.append(current);return
            # Lists retain one text element per source item, including nested lists.
            if node.find(['ul','ol','table']):
                for child in node.contents:visit(child)
                return
            css=' '.join(node.get_attribute_list('class')).lower()
            emit(node,heading='titre' in css or node.name.startswith('h') or bool((match:=NUMBER.match(text_of(node))) and match[1].count('.')>=2))
            return
        if node.name in {'math','object','iframe','canvas'}:
            s=section();position=len(s.content)
            result.anomalies.append(Anomaly('nontext_content',f'Élément {node.name} hors tableau à transcrire : {node.get("src", "")}',s.number,position))
            s.content.append(Text(text=text_of(node,consumed).strip()));return
        # Preserve contiguous inline text as one flow, not one block per span.
        inline=[]
        def flush() -> None:
            if inline:
                text=''.join(text_of(child,consumed) for child in inline).strip()
                if text:section().content.append(Text(text=text))
                inline.clear()
        for child in node.contents:
            if isinstance(child,Tag) and (child.name in BLOCKS|{'table','div','ul','ol','section','article','math','object','iframe','canvas'}
                    or any('titre' in c.lower() for c in child.get_attribute_list('class'))):
                flush();visit(child)
            else:inline.append(child)
        flush()
    visit(panel)
    if [s.number for s in document.sections[:2]] == [None, '1']:
        document.sections[0].title = 'Préambule'
    expected={id(n) for n in panel.find_all(string=True) if str(n).strip() and not ignored(n)
              and not any(ignored(p) for p in n.parents if p is not panel)}
    missing=expected-consumed
    if missing:result.anomalies.append(Anomaly('text_coverage',f'{len(missing)} fragment(s) source non représenté(s)'))
    if pending:
        try:
            batch=capture_tables(raw,[item[0] for item in pending],max_workers=max_workers)
            result.metrics={'browser_launches':batch.browser_launches,'html_loads':batch.html_loads,'capture_requests':len(pending)}
            if len(batch.outcomes)!=len(pending):raise ValueError('Nombre de résultats de capture incorrect')
            outcomes=batch.outcomes
        except Exception as exc:outcomes=tuple(exc for _ in pending)
        for (_,s,slot,position),outcome in zip(pending,outcomes):
            if isinstance(outcome,Exception):
                result.anomalies.append(Anomaly('capture_failed',str(outcome),s.number,position));continue
            try:
                path,digest=publish_png(image_root,outcome.png);slot.image_path=str(path.resolve());result.image_sha256[slot.image_path]=digest
                for warning in outcome.warnings:
                    result.anomalies.append(Anomaly('render_warning',warning,s.number,position,False))
            except (OSError,ValueError) as exc:result.anomalies.append(Anomaly('image_publication',str(exc),s.number,position))
    result.anomalies.extend(structure_issues(document))
    result.metrics.update(sections=len(document.sections),tables=sum(1 for n in panel.find_all('table')),
                          source_text_nodes=len(expected),uncovered_text_nodes=len(missing))
    return result
