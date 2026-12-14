"""MEDIS-28 local publication, rejection and automatic manual-correction revalidation.

Only document-level manifests are persisted. RAW/catalog and corrected inputs
are read-only. A validated file is the current eligible version, not a medical
certification; every published/generated version is retained by content hash.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
import hashlib
import json
import os
import re
from pathlib import Path
import sqlite3
import tempfile
from urllib.parse import urlsplit
from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from .rcp_ema_qualification import EmaDocument

from pydantic import ValidationError

from .rcp_catalog import RcpDocumentCatalog
from .rcp_html_render import _sync_directory, png_dimensions
from .rcp_sections import (Anomaly, Document, Extraction, Heading, MedicineStatus,
                           REVISION, TableImage, Text, extract_sections, structure_issues)

try:
    import fcntl
except ImportError:
    fcntl = None


def json_bytes(value: object) -> bytes:
    return (json.dumps(value,ensure_ascii=False,sort_keys=True,indent=2,allow_nan=False)+'\n').encode()


def digest(path: Path) -> str:
    with path.open('rb') as stream:return hashlib.file_digest(stream,'sha256').hexdigest()


def atomic_write(path: Path, content: bytes, *, immutable: bool=False) -> None:
    path.parent.mkdir(parents=True,exist_ok=True)
    temporary=None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent,prefix='.medis28-',delete=False) as stream:
            temporary=stream.name;stream.write(content);stream.flush();os.fsync(stream.fileno())
        if immutable:
            try:os.link(temporary,path)
            except FileExistsError:
                if path.read_bytes()!=content:raise ValueError(f'Immutable version mismatch: {path}')
        else:os.replace(temporary,path);temporary=None
        _sync_directory(path.parent)
    finally:
        if temporary is not None:os.unlink(temporary)


@contextmanager
def workspace_lock(root: Path):
    if fcntl is None:raise RuntimeError('MEDIS-28 publication requires platform file locking')
    root.mkdir(parents=True,exist_ok=True)
    with (root/'.medis28.lock').open('a+b') as lock:
        fcntl.flock(lock.fileno(),fcntl.LOCK_EX)
        try:yield lock
        finally:fcntl.flock(lock.fileno(),fcntl.LOCK_UN)


def source_context(catalog: RcpDocumentCatalog, sha: str, cis: str) -> tuple[str,list[MedicineStatus],dict]:
    """Read all provenance for the RAW, and exact scoped medicine statuses."""
    with closing(sqlite3.connect(catalog.database.resolve().as_uri()+'?mode=ro',uri=True)) as connection:
        connection.row_factory=sqlite3.Row
        acquisitions=[dict(row) for row in connection.execute('SELECT * FROM bdpm_rcp_acquisition WHERE sha256=? ORDER BY id',(sha,))]
        associations=[dict(row) for row in connection.execute('''SELECT a.*,r.snapshot_id,r.source_url FROM bdpm_rcp_association a
            JOIN bdpm_rcp_acquisition r ON a.acquisition_id=r.id WHERE r.sha256=? ORDER BY a.acquisition_id,a.cis''',(sha,))]
        selected=[a for a in associations if a['cis']==cis and a['source']=='BDPM' and a['document_type']=='HTML']
        urls=sorted({row['source_url'] for row in selected})
        if not urls:raise ValueError('No local BDPM HTML association for the requested CIS/RAW')
        if any(urlsplit(url).hostname!='base-donnees-publique.medicaments.gouv.fr' for url in urls):
            raise ValueError('Non-BDPM source URL in local association')
        statuses=[]
        for snapshot,associated_cis in sorted({(a['snapshot_id'],a['cis']) for a in associations}):
            rows=connection.execute('SELECT * FROM bdpm_cis_raw WHERE snapshot_id=? AND cis=?',(snapshot,associated_cis)).fetchall()
            if not rows:raise ValueError(f'Medicine statuses unavailable: {snapshot}/{associated_cis}')
            for row in rows:
                for field in ('authorization_status','commercialization_status','availability_status'):
                    statuses.append(MedicineStatus(cis=associated_cis,source='bdpm_cis_raw',
                        context=field,value=row[field],snapshot_id=snapshot))
    return urls[0],statuses,dict(acquisitions=acquisitions,associations=associations)


def image_issues(document: Document | EmaDocument, hashes: dict[str,str], *, manual: bool) -> tuple[list[Anomaly],dict[str,str]]:
    issues=[];actual_hashes={}
    for section in document.sections:
        for index,item in enumerate(section.content):
            if not isinstance(item,TableImage):continue
            try:
                if not item.image_path:raise ValueError('PNG absent')
                path=Path(item.image_path)
                png_dimensions(path.read_bytes());actual=digest(path)
                expected=hashes.get(item.image_path)
                if expected is not None and actual!=expected:raise ValueError('SHA-256 PNG différent de la version enregistrée')
                if not manual and expected is None:raise ValueError('PNG sans empreinte de génération')
                if manual and expected is None:
                    issues.append(Anomaly('manual_image','PNG manuel contrôlé techniquement, sans preuve d’équivalence visuelle au RAW',section.number,index,False))
                actual_hashes[item.image_path]=actual
            except (OSError,ValueError) as exc:issues.append(Anomaly('image_integrity',str(exc),section.number,index))
    return issues,actual_hashes


def correction_issues(candidate: Document | EmaDocument, baseline: Document | EmaDocument, *,
                      structure_check: Callable[[Document | EmaDocument], list[Anomaly]] = structure_issues) -> list[Anomaly]:
    """Technical conformance only; a user-authorized transcript may differ.

    Medical wording/values cannot be certified automatically. Changes are logged,
    not silently described as source equality or medically validated content.
    """
    issues=structure_check(candidate)
    if candidate.model_dump(exclude={'sections'})!=baseline.model_dump(exclude={'sections'}):
        issues.append(Anomaly('identity_changed','Identité, RAW, URL, édition ou statuts source modifiés'))
    source_numbers=[s.number for s in baseline.sections]
    corrected_numbers=[s.number for s in candidate.sections]
    missing=Counter(source_numbers)-Counter(corrected_numbers)
    added=Counter(corrected_numbers)-Counter(source_numbers)
    for number,count in missing.items():
        issues.append(Anomaly('source_section_missing',
            f'Rubrique source {number!r} supprimée ou renommée ({count} occurrence(s))',number))
    if added:
        issues.append(Anomaly('section_identifier_changed',
            f'Identifiants de rubriques absents de l’extraction initiale : {dict(added)!r}'))
    if not missing and not added and source_numbers!=corrected_numbers:
        issues.append(Anomaly('source_section_order','Ordre des rubriques différent de l’extraction initiale'))
    for original,corrected in zip(baseline.sections,candidate.sections):
        if original.number!=corrected.number:continue  # Identity/order errors reported above.
        before=[item for item in original.content if isinstance(item,TableImage)]
        after=[item for item in corrected.content if isinstance(item,TableImage)]
        if original.number!='4.8' and len(before)!=len(after):
            issues.append(Anomaly('table_count_changed','Tous les tableaux hors 4.8 doivent rester des PNG',original.number))
        if len(original.content)!=len(corrected.content):
            issues.append(Anomaly('content_layout_changed','Nombre et positions des éléments source à conserver',original.number))
        known_paths={item.image_path for item in before if item.image_path}
        for index,(old,new) in enumerate(zip(original.content,corrected.content)):
            if isinstance(old,TableImage):
                if not isinstance(new,TableImage):
                    if original.number!='4.8':
                        issues.append(Anomaly('table_order_changed','Tableau déplacé ou remplacé hors 4.8',original.number,index))
                elif new.image_path in known_paths and new.image_path!=old.image_path:
                    issues.append(Anomaly('image_order_changed','Ordre des PNG source modifié',original.number,index))
            elif isinstance(new,TableImage):
                issues.append(Anomaly('content_order_changed','Texte source remplacé par un tableau',original.number,index))
        if original.content and not corrected.content:
            issues.append(Anomaly('empty_section','Rubrique source vidée par la correction',original.number))
    if candidate.sections!=baseline.sections:
        issues.append(Anomaly('manual_transcription','Transcription manuelle acceptée sous contrôles techniques ; fidélité médicale non certifiée',blocking=False))
    return issues


def unresolved_source_issues(source: Extraction, candidate: Document) -> list[Anomaly]:
    """Only a repeated, problem-specific check may clear a source blocker.

    Ambiguous 4.8 tables are warnings while retained as checked PNGs, not proof
    that an edited transcription is correct. Omitted non-text content remains
    blocking. Likewise, decoding a manual PNG cannot establish
    the completeness of a failed RAW capture. These and unknown blockers remain
    until a fresh extraction actually resolves their cause.
    """
    current=structure_issues(candidate)
    structural={'missing_section','duplicate_section','section_order','unassigned_content'}
    unresolved=[]
    for issue in source.anomalies:
        if issue.code=='adverse_fallback':
            sections=[s for s in candidate.sections if s.number==issue.section]
            index=issue.content_index
            item=sections[0].content[index] if len(sections)==1 and index is not None and 0<=index<len(sections[0].content) else None
            # The warning is acceptable because the table is preserved as an
            # image, whose integrity is checked before publication. Arbitrary
            # replacement text must not bypass the source ambiguity.
            if not isinstance(item,TableImage):
                unresolved.append(replace(issue,blocking=True,
                    message=issue.message+' ; tableau PNG non conservé, transcription non vérifiable'))
            else:unresolved.append(issue)
            continue
        if issue.blocking and issue.code in structural:
            if not any(check.code==issue.code for check in current):continue
        elif issue.blocking and issue.code=='empty_text':
            sections=[s for s in candidate.sections if s.number==issue.section]
            index=issue.content_index
            if len(sections)==1 and index is not None and 0<=index<len(sections[0].content):
                item=sections[0].content[index]
                if isinstance(item,(Text,Heading)) and item.text.strip():continue
        unresolved.append(issue)
    return unresolved


class SectionStore:
    def __init__(self,root: Path):self.root=Path(root)

    def _archive(self,document: Document) -> str:
        content=json_bytes(document.model_dump(mode='json'));sha=hashlib.sha256(content).hexdigest()
        atomic_write(self.root/'history'/document.document_id/(sha+'.json'),content,immutable=True)
        return sha

    def process(self,catalog: RcpDocumentCatalog,raw_sha256: str,cis: str,*,max_workers: int=2) -> dict:
        """Explicit offline batch. Never overwrite any corrected/<id>.json input."""
        with workspace_lock(self.root):
            return self._process_locked(catalog,raw_sha256,cis,max_workers=max_workers)

    def _process_locked(self,catalog: RcpDocumentCatalog,raw_sha256: str,cis: str,*,max_workers: int=2) -> dict:
        raw=catalog.read(raw_sha256)
        url,statuses,provenance=source_context(catalog,raw_sha256,cis)
        uri='sqlite:'+catalog.database.resolve().as_uri()[5:]+'#sha256='+raw_sha256
        result=extract_sections(raw,cis=cis,source_url=url,raw_path=uri,statuses=statuses,
            image_root=self.root/'images',max_workers=max_workers)
        return self._publish(result,raw_sha256,provenance)

    def _publish(self,result: Extraction,raw_sha256: str,provenance: dict) -> dict:
        baseline=result.document;identifier=baseline.document_id
        baseline_sha=self._archive(baseline)
        state_path=self.root/'.state'/(identifier+'.json')
        previous=json.loads(state_path.read_text()) if state_path.exists() else None
        # An unchanged source may reuse trust in existing PNGs, but never an
        # unvalidated JSON correction. Revalidate the corrected file on every run.
        hashes=dict(result.image_sha256)
        if previous and previous['raw_sha256']==raw_sha256:
            hashes={**previous.get('image_sha256',{}),**hashes}
        candidate=baseline;issues=list(result.anomalies)
        corrected_path=self.root/'corrected'/(identifier+'.json')
        correction_sha=None
        manual_required=bool(previous and (previous.get('manual_correction_required') or previous.get('correction_sha256')))
        if manual_required and not corrected_path.exists():
            issues.append(Anomaly('manual_correction_missing','Correction précédemment publiée absente : réextraction automatique bloquée, version historique conservée'))
        if corrected_path.exists():
            manual_required=True
            corrected_bytes=corrected_path.read_bytes()
            correction_sha=hashlib.sha256(corrected_bytes).hexdigest()
            try:
                candidate=Document.model_validate_json(corrected_bytes)
                issues=correction_issues(candidate,baseline)
                for issue in unresolved_source_issues(result,candidate):
                    if issue not in issues:issues.append(issue)
            except (ValidationError,ValueError) as exc:
                candidate=baseline;issues=[*result.anomalies,Anomaly('correction_invalid',str(exc))]
        image_errors,image_hashes=image_issues(candidate,hashes,manual=correction_sha is not None)
        issues.extend(image_errors)
        passed=not any(issue.blocking for issue in issues)
        candidate_sha=self._archive(candidate)
        document_bytes=json_bytes(candidate.model_dump(mode='json'))
        anomaly_data=dict(document_id=identifier,revision=REVISION,raw_sha256=raw_sha256,
            technically_validated=passed,medical_fidelity='not_certified',
            issues=[asdict(issue) for issue in issues])
        validated=self.root/'validated'/(identifier+'.json')
        if not passed and validated.exists():
            old_bytes=validated.read_bytes();old_sha=hashlib.sha256(old_bytes).hexdigest()
            atomic_write(self.root/'history'/identifier/(old_sha+'.json'),old_bytes,immutable=True)
            validated.unlink();_sync_directory(validated.parent)
        # Save the editable candidate and one consolidated current anomaly report.
        folder=self.root/'anomalies'/identifier
        atomic_write(folder/'extraction.json',document_bytes)
        atomic_write(folder/'anomalies.json',json_bytes(anomaly_data))
        if passed:atomic_write(validated,document_bytes)
        state=dict(document_id=identifier,revision=REVISION,raw_sha256=raw_sha256,
            baseline_sha256=baseline_sha,candidate_sha256=candidate_sha,
            correction_sha256=correction_sha,technically_validated=passed,
            manual_correction_required=manual_required,
            image_sha256=image_hashes,provenance=provenance,metrics=result.metrics,
            source_anomalies=[asdict(issue) for issue in result.anomalies])
        # Audit versions retain correction decisions and issues, not just JSON text.
        audit_bytes=json_bytes(dict(state=state,anomalies=anomaly_data))
        audit_sha=hashlib.sha256(audit_bytes).hexdigest()
        atomic_write(self.root/'history'/identifier/('audit-'+audit_sha+'.json'),audit_bytes,immutable=True)
        atomic_write(state_path,json_bytes(state))
        return dict(document_id=identifier,validated=passed,anomalies=len(issues),
                    blocking=sum(issue.blocking for issue in issues),candidate_sha256=candidate_sha,
                    metrics=result.metrics,anomalies_path=str(folder/'anomalies.json'))

    def revalidate(self,identifier: str) -> dict:
        """Revalidate a deposited correction without silently treating it as auto text.

        Re-read the original catalog and regenerate current source expectations;
        this is an explicit batch command, not an external watcher/service.
        """
        if not re.fullmatch(r'BDPM-RCP-\d{8}',identifier):raise ValueError('Invalid document ID')
        with workspace_lock(self.root):
            state=json.loads((self.root/'.state'/(identifier+'.json')).read_text())
            baseline_path=self.root/'history'/identifier/(state['baseline_sha256']+'.json')
            if digest(baseline_path)!=state['baseline_sha256']:raise ValueError('Baseline integrity mismatch')
            baseline=Document.model_validate_json(baseline_path.read_bytes())
            from urllib.parse import unquote
            uri=urlsplit(baseline.raw_path)
            catalog=RcpDocumentCatalog(Path(unquote(uri.path)))
            return self._process_locked(catalog,state['raw_sha256'],baseline.cis)


def main() -> None:
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,default=Path('ingested_data/medis28/extractions'))
    sub=parser.add_subparsers(dest='command',required=True)
    extract=sub.add_parser('extract');extract.add_argument('--catalog',type=Path,required=True)
    extract.add_argument('--raw-sha256',required=True);extract.add_argument('--cis',required=True)
    extract.add_argument('--max-workers',type=int,default=2)
    revalidate=sub.add_parser('revalidate');selection=revalidate.add_mutually_exclusive_group(required=True);selection.add_argument('--document-id');selection.add_argument('--all',action='store_true')
    args=parser.parse_args();store=SectionStore(args.output)
    if args.command=='extract':
        result=store.process(RcpDocumentCatalog(args.catalog),args.raw_sha256,args.cis,max_workers=args.max_workers)
    elif args.all:
        result=[store.revalidate(path.stem) for path in sorted((args.output/'corrected').glob('BDPM-RCP-*.json'))]
    else:result=store.revalidate(args.document_id)
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=='__main__':main()
