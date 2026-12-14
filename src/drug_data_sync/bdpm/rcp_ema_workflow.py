"""MEDIS-34: offline EMA technical validation, immutable history and bounded resume.

Uncertain reading order/ambiguous-footer blockers remain unresolved. No medical
admission, no external watcher, no RAW/old-checkpoint writes and no retry loop.
"""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
from importlib.metadata import version
import json
import math
from pathlib import Path
import re
import subprocess
import sys
import time

from pydantic import ValidationError

from . import rcp_ema_pdf, rcp_ema_qualification, rcp_ema_sections, rcp_ema_source, rcp_sections
from .rcp_ema_qualification import EmaDocument, catalogue_documents
from .rcp_ema_sections import ProjectionReview, ema_structure_issues
from .rcp_ema_source import read_ema_source
from .rcp_html_render import _sync_directory, png_dimensions
from .rcp_section_workflow import atomic_write, correction_issues, digest, image_issues, json_bytes, workspace_lock
from .rcp_sections import Heading, TableImage, Text, structure_issues

REVISION = 'ema-cis-workflow-v3'


def _sha(value: object) -> str:
    return hashlib.sha256(json_bytes(value)).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def compatibility() -> dict:
    code = {}
    for module in (rcp_ema_sections, rcp_ema_pdf, rcp_ema_source, rcp_ema_qualification, rcp_sections):
        source = module.__file__
        if source is None:
            raise RuntimeError('EMA source fingerprint unavailable: '+module.__name__)
        code[module.__name__] = digest(Path(source))
    return dict(workflow_revision=REVISION, workflow_code_sha256=digest(Path(__file__)),
        python=f'{sys.version_info.major}.{sys.version_info.minor}', pymupdf=version('pymupdf'), code=code)


def load_draft(folder: Path, expected_manifest_sha: str, raw_sha: str) -> dict:
    """Verify the checkpoint-bound manifest, every JSON and every referenced PNG."""
    manifest_path = folder/'manifest.json'
    if digest(manifest_path) != expected_manifest_sha:
        raise ValueError('EMA artifact manifest SHA mismatch')
    manifest = json.loads(manifest_path.read_text())
    if manifest['primitive_reader']['raw_sha256'] != raw_sha or manifest['qualification']['raw_sha256'] != raw_sha:
        raise ValueError('EMA artifact RAW identity mismatch')
    if (manifest['code_sha256'] != digest(Path(rcp_ema_sections.__file__))
            or manifest['primitive_reader']['code_sha256'] != digest(Path(rcp_ema_pdf.__file__))
            or manifest['primitive_reader']['source_reader_sha256'] != digest(Path(rcp_ema_source.__file__))
            or manifest['primitive_reader']['engine_version'] != version('pymupdf')):
        raise ValueError('EMA artifact incompatible extraction revision/engine')
    qualified_units = manifest['qualification']['spans']
    cursor = 0
    for unit in qualified_units:
        if unit['start'] != cursor or type(unit['end']) is not int or unit['end'] <= cursor:
            raise ValueError('EMA documentary boundaries overlap or omit source lines')
        cursor = unit['end']
    if cursor != len(manifest['qualification']['source_lines']) or cursor != manifest['source_line_count']:
        raise ValueError('EMA documentary boundary coverage mismatch')
    names = {'extraction.json', 'anomalies.json', 'captures.json'}
    if set(manifest['file_sha256']) != names:
        raise ValueError('EMA artifact JSON inventory mismatch')
    for name in names:
        if digest(folder/name) != manifest['file_sha256'][name]:
            raise ValueError('EMA artifact JSON SHA mismatch: '+name)
    data = {name: json.loads((folder/name).read_text()) for name in names}
    documents = [EmaDocument.model_validate(d) for d in data['extraction.json']]
    identifiers = [d.document_id for d in documents]
    qualified = [r['document_id'] for r in catalogue_documents(manifest['qualification'])]
    if identifiers != qualified or len(set(identifiers)) != len(identifiers):
        raise ValueError('EMA CIS document inventory/order differs from catalogue')
    for document in documents:
        if document.raw_path != manifest['qualification']['raw_path'] or not document.raw_path.endswith('#sha256='+raw_sha):
            raise ValueError('EMA document RAW identity mismatch')
    for path, expected in manifest['image_sha256'].items():
        png_dimensions(Path(path).read_bytes())
        if digest(Path(path)) != expected:
            raise ValueError('EMA artifact PNG SHA mismatch: '+path)
    for document in documents:
        for section in document.sections:
            for item in section.content:
                if isinstance(item, TableImage) and item.image_path and item.image_path not in manifest['image_sha256']:
                    raise ValueError('EMA table PNG absent from manifest')
    return dict(manifest=manifest, documents=documents, diagnostics=data['anomalies.json'], captures=data['captures.json'])


def unresolved_pdf_issues(issues: list[dict], candidate: EmaDocument) -> list[dict]:
    current = ema_structure_issues(candidate)
    unresolved = []
    for original in issues:
        issue = dict(original)
        if issue['code'] == 'adverse_fallback':
            sections = ([candidate.sections[issue['section_index']]]
                if type(issue.get('section_index')) is int and 0 <= issue['section_index'] < len(candidate.sections)
                else [s for s in candidate.sections if s.number == issue.get('section')])
            index = issue.get('content_index')
            item = (sections[0].content[index] if len(sections) == 1 and type(index) is int
                    and 0 <= index < len(sections[0].content) else None)
            if issue.get('image_path','legacy') is not None and not isinstance(item, TableImage):
                issue.update(blocking=True, message=issue['message']+' ; PNG source non conservé')
        elif issue.get('blocking') and issue['code'] in {'missing_section', 'duplicate_section', 'section_order', 'unassigned_content'}:
            if not any(i.code == issue['code'] for i in current):
                continue  # A specific structural check, never an arbitrary edit.
        elif issue.get('blocking') and issue['code'] == 'empty_text':
            sections = ([candidate.sections[issue['section_index']]]
                if type(issue.get('section_index')) is int and 0 <= issue['section_index'] < len(candidate.sections)
                else [s for s in candidate.sections if s.number == issue.get('section')])
            index = issue.get('content_index')
            if len(sections) == 1 and type(index) is int and 0 <= index < len(sections[0].content):
                item = sections[0].content[index]
                if isinstance(item, (Text, Heading)) and item.text.strip():
                    continue
        unresolved.append(issue)
    return unresolved


def documentary_heading_issues(candidate: EmaDocument, baseline: EmaDocument) -> list[dict]:
    """Preserve Notice/annex substructure, without certifying edited wording.

    Transcription may change at a fixed position, but a numbered subheading
    cannot silently disappear, become body text or change its source number.
    Known heading texts moved to another position also expose reordering.
    """
    issues=[]
    for section_index,(original,corrected) in enumerate(zip(baseline.sections,candidate.sections)):
        if original.number is not None or corrected.number is not None:
            continue
        if corrected!=original and any(corrected==other for index,other in enumerate(baseline.sections)
                                        if index!=section_index):
            issues.append(dict(code='documentary_context_changed',blocking=True,section_index=section_index,
                message='Partie documentaire source déplacée, y compris entre rubriques de même titre'))
        source_positions: dict[str,set[int]] = {}
        for index,item in enumerate(original.content):
            if isinstance(item,Heading):
                source_positions.setdefault(item.text,set()).add(index)
        for index,(old,new) in enumerate(zip(original.content,corrected.content)):
            changed=isinstance(old,Heading)!=isinstance(new,Heading)
            if isinstance(old,Heading) and isinstance(new,Heading):
                old_marker=re.match(r'^(\d+[.)])(?:\s|$)',old.text.strip())
                new_marker=re.match(r'^(\d+[.)])(?:\s|$)',new.text.strip())
                changed=(old_marker.group(1) if old_marker else None)!=(new_marker.group(1) if new_marker else None)
                if new.text in source_positions and index not in source_positions[new.text]:
                    changed=True
            if changed:
                issues.append(dict(code='documentary_heading_changed',blocking=True,
                    section_index=section_index,content_index=index,section=original.number,
                    message='Sous-rubrique Notice/annexe supprimée, déplacée ou repère source modifié'))
    return issues


class EmaSectionStore:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()

    def _archive(self, identifier: str, content: bytes, prefix: str = '') -> str:
        sha = hashlib.sha256(content).hexdigest()
        atomic_write(self.root/'history'/identifier/(prefix+sha+'.json'), content, immutable=True)
        return sha

    def _save(self, state: dict) -> None:
        content = json_bytes(state)
        sha = hashlib.sha256(content).hexdigest()
        atomic_write(self.root/'history'/('RAW-'+state['raw_sha256'])/('state-'+sha+'.json'), content, immutable=True)
        atomic_write(self.root/'.ema-state'/(state['raw_sha256']+'.json'), content)

    def _revoke(self, identifiers: list[str], *, legacy_only: bool = False, raw_sha: str | None = None) -> None:
        for identifier in identifiers:
            if not re.fullmatch(r'(?:EMA-RCP-\d{8}|EMA-[a-f0-9]{64}-U\d{4})', identifier):
                raise ValueError('Invalid EMA unit identifier')
            for directory in (('validated',) if legacy_only else ('technically_validated', 'validated')):
                current = self.root/directory/(identifier+'.json')
                if current.exists():
                    if raw_sha is not None:
                        current_data = json.loads(current.read_text())
                        if not current_data.get('raw_path', '').endswith('#sha256='+raw_sha):
                            continue  # Never revoke another source's current CIS version.
                    self._archive(identifier, current.read_bytes())
                    current.unlink()
                    _sync_directory(current.parent)

    def process(self, catalog: Path, raw_sha256: str, *, review: ProjectionReview | None = None,
                retry_transient: bool = False, max_attempts: int = 3, timeout: float = 600) -> dict:
        with workspace_lock(self.root) as lock:
            return self._process_locked(catalog, raw_sha256, review=review,
                retry_transient=retry_transient, max_attempts=max_attempts, timeout=timeout,
                lock_fd=lock.fileno())

    def _process_locked(self, catalog: Path, raw_sha256: str, *, lock_fd: int,
                        review: ProjectionReview | None = None, retry_transient: bool = False,
                        max_attempts: int = 3, timeout: float = 600) -> dict:
        """Run only while holding the workspace lock, including review/state reads."""
        if not re.fullmatch('[a-f0-9]{64}', raw_sha256):
            raise ValueError('Invalid RAW SHA-256')
        if type(max_attempts) is not int or max_attempts < 1 or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError('Positive finite timeout and positive max_attempts required')
        review = review or ProjectionReview(raw_sha256)
        rcp_ema_sections._validate_review(review, raw_sha256)
        path = self.root/'.ema-state'/(raw_sha256+'.json')
        state: dict = json.loads(path.read_text()) if path.exists() else dict(revision=REVISION,
            raw_sha256=raw_sha256, catalog=str(catalog.resolve()), compatibility=compatibility(),
            review_sha256=_sha(asdict(review)), phase='new', attempts=[], quality_attempts=[], units=[])
        if (state['raw_sha256'] != raw_sha256 or state['revision'] != REVISION
                or state['catalog'] != str(catalog.resolve()) or state['compatibility'] != compatibility()
                or state['review_sha256'] != _sha(asdict(review))):
            self._revoke(state.get('units', []), raw_sha=raw_sha256)
            raise ValueError('EMA checkpoint incompatible with code, catalog or review; choose a new workspace')
        state['max_attempts'] = max_attempts
        # Reacquiring the inherited flock proves that no old worker is
        # still writing. A completed orphan can be adopted without extraction.
        if state['phase'] == 'running':
            attempt = state['attempts'][-1]
            folder = self.root/attempt['folder']
            if (folder/'manifest.json').exists():
                try:
                    manifest_sha = digest(folder/'manifest.json')
                    load_draft(folder, manifest_sha, raw_sha256)
                except (ValueError, KeyError, OSError) as exc:
                    attempt.update(status='deterministic_error', cause=f'Invalid orphan artifact: {exc}', ended_at=_now())
                    state['phase'] = 'deterministic_error'; self._save(state)
                    return state
                state.update(artifact_folder=attempt['folder'], artifact_manifest_sha256=manifest_sha, phase='quality_pending')
                attempt.update(status='recovered_artifact', cause='unfinished_checkpoint_with_complete_artifact', ended_at=_now())
            else:
                attempt.update(status='transient_error', cause='interrupted_process', ended_at=_now())
                state['phase'] = 'transient_error'
            self._save(state)
        if 'artifact_folder' not in state:
            if state['phase'] == 'deterministic_error' or state['phase'] == 'transient_error' and not retry_transient:
                return state
            if len(state['attempts']) >= max_attempts:
                return state | {'retry_limit_reached': True}
            # Verify source before launching. Deterministic failures never
            # trigger an implicit extraction retry on the next command.
            try:
                read_ema_source(catalog, raw_sha256)
            except (ValueError, KeyError, OSError) as exc:
                state['phase'] = 'deterministic_error'
                state['attempts'].append(dict(status='deterministic_error', cause=str(exc), started_at=_now(), ended_at=_now()))
                self._save(state)
                return state
            attempt: dict = dict(number=len(state['attempts'])+1, status='running', started_at=_now())
            attempt['folder'] = f'runs/{raw_sha256}/attempt-{attempt["number"]:04d}'
            state['attempts'].append(attempt); state['phase'] = 'running'; self._save(state)
            review_path = self.root/'inputs'/(_sha(asdict(review))+'.json')
            atomic_write(review_path, json_bytes(asdict(review)), immutable=True)
            folder = self.root/attempt['folder']
            started = time.monotonic()
            try:
                completed = self._launch(catalog, raw_sha256, folder, review_path, timeout, lock_fd)
                attempt['returncode'] = completed.returncode
                if completed.returncode:
                    attempt.update(status='transient_error' if completed.returncode < 0 else 'deterministic_error',
                        cause='process_signal' if completed.returncode < 0 else 'extractor_error')
                else:
                    artifact_sha = digest(folder/'manifest.json')
                    load_draft(folder, artifact_sha, raw_sha256)
                    state.update(artifact_folder=attempt['folder'], artifact_manifest_sha256=artifact_sha)
                    attempt.update(status='extracted', cause=None)
            except subprocess.TimeoutExpired:
                attempt.update(status='transient_error', cause='timeout')
            except KeyboardInterrupt:
                attempt.update(status='transient_error', cause='interrupted_process', ended_at=_now(),
                    duration_seconds=time.monotonic()-started)
                state['phase'] = 'transient_error'; self._save(state)
                raise
            except (ValueError, KeyError, OSError) as exc:
                attempt.update(status='deterministic_error', cause=f'{type(exc).__name__}: {exc}')
            attempt.update(ended_at=_now(), duration_seconds=time.monotonic()-started)
            state['phase'] = 'quality_pending' if 'artifact_folder' in state else attempt['status']
            self._save(state)
        if 'artifact_folder' not in state:
            return state
        if state['quality_attempts'] and 'status' not in state['quality_attempts'][-1]:
            state['quality_attempts'][-1].update(status='interrupted', cause='unfinished_quality_checkpoint', recovered_at=_now())
        quality: dict = dict(started_at=_now())
        state['quality_attempts'].append(quality); state['phase'] = 'quality_pending'; self._save(state)
        try:
            artifact = load_draft(self.root/state['artifact_folder'], state['artifact_manifest_sha256'], raw_sha256)
            _, provenance = read_ema_source(catalog, raw_sha256)
            qualified = artifact['manifest']['qualification']
            if any(qualified[key] != provenance[key] for key in ('acquisitions', 'associations', 'source_statuses')):
                raise ValueError('EMA source provenance/statuses changed since extraction')
            state['units'] = [d.document_id for d in artifact['documents']]
            self._save(state)
            results = [self._publish_document(d, artifact, raw_sha256) for d in artifact['documents']]
            state.update(phase='completed', results=results)
            quality.update(status='checked', ended_at=_now())
        except (ValueError, KeyError, OSError) as exc:
            self._revoke(state.get('units', []), raw_sha=raw_sha256)
            state['phase'] = 'artifact_error'
            state['results'] = [r | {'technically_validated': False, 'admission': 'not_admitted',
                'medical_fidelity': 'not_certified', 'artifact_error': True} for r in state.get('results', [])]
            quality.update(status='deterministic_error', cause=f'{type(exc).__name__}: {exc}', ended_at=_now())
        self._save(state)
        return state

    def revalidate(self, raw_sha256: str) -> dict:
        if not re.fullmatch('[a-f0-9]{64}', raw_sha256):
            raise ValueError('Invalid RAW SHA-256')
        with workspace_lock(self.root) as lock:
            state = json.loads((self.root/'.ema-state'/(raw_sha256+'.json')).read_text())
            if 'artifact_folder' not in state:
                raise ValueError('No completed artifact to revalidate; use explicit extraction/retry')
            path = self.root/'inputs'/(state['review_sha256']+'.json')
            data = json.loads(path.read_text())
            if _sha(data) != state['review_sha256']:
                raise ValueError('Review input SHA mismatch')
            review = rcp_ema_sections.review_from_dict(data)
            return self._process_locked(Path(state['catalog']), raw_sha256, review=review,
                                max_attempts=state['max_attempts'], lock_fd=lock.fileno())

    def _launch(self, catalog: Path, sha: str, folder: Path, review_path: Path,
                timeout: float, lock_fd: int) -> subprocess.CompletedProcess:
        log = folder.parent/(folder.name+'.log')
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open('xb') as output:
            return subprocess.run([sys.executable, '-m', 'scripts.project_ema_pdf',
                '--catalog', str(catalog.resolve()), '--sha256', sha, '--output', str(folder),
                '--review', str(review_path)], stdout=output, stderr=subprocess.STDOUT,
                timeout=timeout, pass_fds=(lock_fd,), check=False)

    def _publish_document(self, baseline: EmaDocument, artifact: dict, raw_sha: str) -> dict:
        identifier = baseline.document_id
        baseline_sha = self._archive(identifier, json_bytes(baseline.model_dump(mode='json')))
        source_issues = [dict(i) for i in artifact['diagnostics'] if i.get('unit_id') in (None, identifier)]
        # Qualifier blockers cannot be removed merely by editing anomalies.json
        # in a deposited correction (or by omitting them from a producer report).
        for issue in artifact['manifest']['qualification']['diagnostics']:
            if issue.get('unit_id') in (None, identifier) and issue not in source_issues:
                source_issues.append(dict(issue))
        q = artifact['manifest']['qualification']
        from .rcp_ema_qualification import status_assertions
        expected_statuses = [s.model_dump() for s in status_assertions(q,baseline.cis)]
        cis_acquisitions = {a['acquisition_id'] for a in q['associations'] if a['cis'] == baseline.cis}
        cis_urls = {a['source_url'] for a in q['acquisitions'] if a['id'] in cis_acquisitions}
        if (baseline.raw_path != q['raw_path'] or baseline.source_url not in cis_urls
                or baseline.document_id not in {r['document_id'] for r in catalogue_documents(q)}
                or baseline.cis_associations != sorted({a['cis'] for a in q['associations']})
                or [s.model_dump() for s in baseline.status_assertions] != expected_statuses):
            source_issues.append(dict(code='source_metadata_mismatch', blocking=True,
                message='Identité, provenance ou statuts EMA différents du catalogue vérifié'))
        status_cis = {s['cis'] for s in q['source_statuses']}
        if not set(baseline.cis_associations) <= status_cis:
            source_issues.append(dict(code='source_status_missing', blocking=True,
                message='Statuts source indisponibles pour certaines associations CIS'))
        source_sections=rcp_ema_sections.source_section_numbers(q)
        structure_check=lambda doc:ema_structure_issues(doc,source_sections=source_sections)
        candidate = baseline; issues = [*source_issues, *[asdict(i) for i in structure_check(baseline)]]
        previous_path = self.root/'.ema-units'/(identifier+'.json')
        previous = json.loads(previous_path.read_text()) if previous_path.exists() else {}
        if previous.get('raw_sha256',raw_sha) != raw_sha:
            raise ValueError('CIS already has another RAW version; explicit source/version review required')
        corrected = self.root/'corrected'/(identifier+'.json')
        correction_sha = None
        manual_required = bool(previous.get('manual_correction_required'))
        hashes = artifact['manifest']['image_sha256']
        if corrected.exists():
            if not manual_required:
                # Record manual intent BEFORE publication: a crash between the
                # current JSON and final audit must never lose this protection.
                marker = previous | dict(document_id=identifier, raw_sha256=raw_sha, manual_correction_required=True)
                self._archive(identifier, json_bytes(marker), 'correction-pending-')
                atomic_write(previous_path, json_bytes(marker))
            manual_required = True
            content = corrected.read_bytes(); correction_sha = hashlib.sha256(content).hexdigest()
            try:
                candidate = EmaDocument.model_validate_json(content)
                issues = [asdict(i) for i in correction_issues(candidate, baseline, structure_check=structure_check)]
                if [(s.number,s.title if s.number is None else None) for s in candidate.sections] != [(s.number,s.title if s.number is None else None) for s in baseline.sections]:
                    issues.append(dict(code='documentary_context_changed', blocking=True, message='Contexte Notice/annexes ou ordre source modifié'))
                issues.extend(documentary_heading_issues(candidate, baseline))
                issues.extend(unresolved_pdf_issues(source_issues, candidate))
                # A new PNG's readability cannot establish equivalence to a
                # reviewed PDF zone. Only identical bytes may change location.
                for old_s, new_s in zip(baseline.sections, candidate.sections):
                    for index, (old, new) in enumerate(zip(old_s.content, new_s.content)):
                        if isinstance(old, TableImage) and isinstance(new, TableImage) and new.image_path != old.image_path:
                            if not new.image_path or digest(Path(new.image_path)) != hashes.get(old.image_path):
                                issues.append(dict(code='manual_pdf_image_unverified', blocking=True, section=old_s.number,
                                    content_index=index, message='PNG modifié sans preuve de complétude source'))
            except (ValidationError, ValueError, OSError) as exc:
                candidate = baseline
                issues = [*source_issues, dict(code='correction_invalid', blocking=True, message=str(exc))]
        elif manual_required:
            issues.append(dict(code='manual_correction_missing', blocking=True,
                message='Correction précédemment utilisée absente ; version historique conservée'))
        image_errors, image_hashes = image_issues(candidate, hashes, manual=correction_sha is not None)
        issues.extend(asdict(i) for i in image_errors)
        passed = not any(i['blocking'] for i in issues)
        candidate_sha = self._archive(identifier, json_bytes(candidate.model_dump(mode='json')))
        report = dict(document_id=identifier, raw_sha256=raw_sha, revision=REVISION,
            technically_validated=passed, medical_fidelity='not_certified', admission='not_admitted', issues=issues)
        folder = self.root/'anomalies'/identifier
        atomic_write(folder/'extraction.json', json_bytes(candidate.model_dump(mode='json')))
        atomic_write(folder/'anomalies.json', json_bytes(report))
        # No MEDIS-34 output is an admission decision. Remove legacy EMA
        # pointers as well, archiving their bytes before any replacement.
        self._revoke([identifier], legacy_only=passed, raw_sha=raw_sha)
        if passed:
            atomic_write(self.root/'technically_validated'/(identifier+'.json'), json_bytes(candidate.model_dump(mode='json')))
        unit_state = dict(document_id=identifier, raw_sha256=raw_sha, baseline_sha256=baseline_sha,
            candidate_sha256=candidate_sha, correction_sha256=correction_sha,
            manual_correction_required=manual_required, image_sha256=image_hashes,
            technically_validated=passed, medical_fidelity='not_certified', admission='not_admitted')
        self._archive(identifier, json_bytes(dict(state=unit_state, anomalies=report)), 'audit-')
        atomic_write(previous_path, json_bytes(unit_state))
        return dict(document_id=identifier, technically_validated=passed,
            medical_fidelity='not_certified', admission='not_admitted', candidate_sha256=candidate_sha,
            blocking=sum(i['blocking'] for i in issues), anomalies_path=str(folder/'anomalies.json'))
