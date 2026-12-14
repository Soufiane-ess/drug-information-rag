"""MEDIS-34 publication is technical only; source blockers are never waived."""
from contextlib import closing, contextmanager
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from drug_data_sync.bdpm.rcp_ema_qualification import EmaDocument
from drug_data_sync.bdpm.rcp_ema_workflow import EmaSectionStore, load_draft
from drug_data_sync.bdpm.rcp_ema_source import read_ema_source
from drug_data_sync.bdpm.rcp_ema_sections import ProjectionReview
from drug_data_sync.bdpm.rcp_section_workflow import atomic_write, digest, json_bytes, workspace_lock
from drug_data_sync.bdpm.rcp_html_render import publish_png
from drug_data_sync.bdpm.rcp_sections import REQUIRED, Section, TableImage, Text, Heading
from drug_data_sync.bdpm import rcp_ema_sections, rcp_ema_pdf, rcp_ema_source
from importlib.metadata import version
from tests import test_ema_pdf, test_bdpm_rcp_sections

MODULE='drug_data_sync.bdpm.rcp_ema_workflow'


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.fixture=test_ema_pdf.CatalogueSourceTests();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        with closing(sqlite3.connect(self.fixture.path)) as db,db:
            db.execute('INSERT INTO bdpm_cis_raw VALUES (?,?,?,?,?)',('60000002','s',None,None,None))
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.store=EmaSectionStore(self.root/'store')
        self.sha=self.fixture.sha
        _,self.provenance=read_ema_source(self.fixture.path,self.sha)
        self.doc=EmaDocument(document_id='EMA-RCP-60000001',cis='60000001',source_url='https://ema.europa.eu/test',
            raw_path='sqlite:'+self.fixture.path.resolve().as_uri()[5:]+'#sha256='+self.sha,
            cis_associations=['60000001','60000002'],
            status_assertions=[dict(cis=s['cis'],snapshot_id=s['snapshot_id'],source='bdpm_cis_raw',context=key,value=s[key])
                for s in self.provenance['source_statuses'] if s['cis']=='60000001' for key in ('authorization_status','commercialization_status','availability_status')],
            sections=[Section(number=n,title=n,content=[Text(text='Source '+n)]) for n in REQUIRED])

    def artifact(self,folder,*,block=True,table=False,extra_issues=()):
        folder.mkdir(parents=True,exist_ok=False)
        doc=self.doc.model_copy(deep=True);hashes={};issues=list(extra_issues)
        if table:
            path,sha=publish_png(folder/'images',test_bdpm_rcp_sections.PNG)
            s=next(s for s in doc.sections if s.number=='4.8');s.content=[TableImage(image_path=str(path))]
            hashes[str(path)]=sha
            issues.append(dict(code='adverse_fallback',message='Reviewed ambiguous grid retained as PNG',blocking=False,
                unit_id=doc.document_id,section='4.8',content_index=0))
        q=dict(raw_sha256=self.sha,raw_path=doc.raw_path,spans=[dict(kind='rcp',start=0,end=1)],
            source_lines=[dict(page=1,native_line=0,text='fixture')],diagnostics=[],**self.provenance)
        if block:
            q['diagnostics']=[dict(code='qualification_review_required',message='Review remains MEDIS-35',blocking=True)]
        manifest=dict(code_sha256=digest(Path(rcp_ema_sections.__file__)),source_line_count=1,qualification=q,
            primitive_reader=dict(raw_sha256=self.sha,code_sha256=digest(Path(rcp_ema_pdf.__file__)),
                source_reader_sha256=digest(Path(rcp_ema_source.__file__)),engine_version=version('pymupdf')),
            image_sha256=hashes,file_sha256={})
        documents=[doc.model_dump(mode='json'),doc.model_copy(update={'document_id':'EMA-RCP-60000002','cis':'60000002',
            'status_assertions':[s.model_copy(update={'cis':'60000002','value':None}) for s in doc.status_assertions]}).model_dump(mode='json')]
        payloads={'extraction.json':documents,'anomalies.json':issues,'captures.json':[]}
        for name,value in payloads.items():
            content=json_bytes(value);atomic_write(folder/name,content,immutable=True)
            manifest['file_sha256'][name]=hashlib.sha256(content).hexdigest()
        atomic_write(folder/'manifest.json',json_bytes(manifest),immutable=True)
        return load_draft(folder,digest(folder/'manifest.json'),self.sha)

    def successful_launch(self,catalog,sha,folder,review,timeout,fd):
        self.assertGreaterEqual(fd,0)
        self.artifact(folder)
        return subprocess.CompletedProcess([],0)

    def run_store(self,**kwargs):
        return self.store.process(self.fixture.path,self.sha,**kwargs)

    def test_completed_and_quality_pending_resume_do_not_extract_again(self):
        with patch.object(self.store,'_launch',side_effect=self.successful_launch) as launch:
            first=self.run_store();second=self.run_store()
        self.assertEqual(launch.call_count,1)
        self.assertEqual(second['phase'],'completed')
        self.assertFalse(second['results'][0]['technically_validated'])
        self.assertEqual(len(second['quality_attempts']),2)
        self.assertEqual(len(second['attempts']),1)
        with patch.object(self.store,'_publish_document',side_effect=KeyboardInterrupt),self.assertRaises(KeyboardInterrupt):self.run_store()
        state=json.loads((self.store.root/'.ema-state'/(self.sha+'.json')).read_text())
        self.assertEqual(state['phase'],'quality_pending')
        with patch.object(self.store,'_launch',side_effect=AssertionError('No extraction on resume')):
            resumed=self.store.revalidate(self.sha)
            self.assertEqual(resumed['phase'],'completed')
            self.assertEqual(len(resumed['attempts']),1)
            self.assertEqual([q['status'] for q in resumed['quality_attempts']],
                             ['checked','checked','interrupted','checked'])
            self.assertEqual(resumed['artifact_manifest_sha256'], first['artifact_manifest_sha256'])

    def test_timeout_requires_explicit_retry_and_history_is_retained(self):
        with patch.object(self.store,'_launch',side_effect=subprocess.TimeoutExpired([],0.01)) as launch:
            state=self.run_store();self.assertEqual(state['phase'],'transient_error')
            self.run_store();self.assertEqual(launch.call_count,1)
        with patch.object(self.store,'_launch',side_effect=self.successful_launch):state=self.run_store(retry_transient=True)
        self.assertEqual([a['status'] for a in state['attempts']],['transient_error','extracted'])
        self.assertEqual(state['attempts'][0]['cause'],'timeout')
        self.assertTrue(list((self.store.root/'history'/('RAW-'+self.sha)).glob('state-*.json')))

    def test_retry_limit_and_deterministic_failure_never_loop(self):
        with patch.object(self.store,'_launch',side_effect=subprocess.TimeoutExpired([],1)) as launch:
            self.run_store(max_attempts=2)
            self.run_store(max_attempts=2,retry_transient=True)
            last=self.run_store(max_attempts=2,retry_transient=True)
        self.assertEqual(launch.call_count,2);self.assertTrue(last['retry_limit_reached'])
        other=EmaSectionStore(self.root/'other')
        with patch.object(other,'_launch',return_value=subprocess.CompletedProcess([],1)) as launch:
            a=other.process(self.fixture.path,self.sha)
            b=other.process(self.fixture.path,self.sha,retry_transient=True)
        self.assertEqual(launch.call_count,1);self.assertEqual(b['phase'],'deterministic_error')

    def test_signal_and_keyboard_interrupt_are_transient(self):
        with patch.object(self.store,'_launch',return_value=subprocess.CompletedProcess([],-9)):
            self.assertEqual(self.run_store()['attempts'][0]['cause'],'process_signal')
        with patch.object(self.store,'_launch',side_effect=KeyboardInterrupt),self.assertRaises(KeyboardInterrupt):
            self.run_store(retry_transient=True)
        state=json.loads((self.store.root/'.ema-state'/(self.sha+'.json')).read_text())
        self.assertEqual(state['attempts'][-1]['cause'],'interrupted_process')

    def test_orphan_complete_artifact_adopted_and_incomplete_orphan_needs_retry(self):
        with patch.object(self.store,'_launch',side_effect=subprocess.TimeoutExpired([],1)):
            state=self.run_store()
        state['phase']='running';state['attempts'][-1]['status']='running';self.store._save(state)
        with patch.object(self.store,'_launch',side_effect=AssertionError('No implicit retry')):
            state=self.run_store()
        self.assertEqual(state['phase'],'transient_error')
        state['phase']='running';self.store._save(state)
        self.artifact(self.store.root/state['attempts'][-1]['folder'])
        with patch.object(self.store,'_launch',side_effect=AssertionError('Reuse complete orphan')):
            state=self.run_store()
        self.assertEqual(state['phase'],'completed')
        self.assertEqual(state['attempts'][-1]['status'],'recovered_artifact')

    def test_json_png_or_manifest_corruption_refuses_reuse_and_revokes(self):
        for target in ('extraction.json','manifest.json','png'):
            with self.subTest(target=target):
                store=EmaSectionStore(self.root/target.replace('.','-'))
                def launch(catalog,sha,folder,review,timeout,fd):
                    self.artifact(folder,table=True);return subprocess.CompletedProcess([],0)
                with patch.object(store,'_launch',side_effect=launch):state=store.process(self.fixture.path,self.sha)
                folder=store.root/state['artifact_folder']
                if target=='png':
                    m=json.loads((folder/'manifest.json').read_text());path=Path(next(iter(m['image_sha256'])))
                else:path=folder/target
                path.write_bytes(path.read_bytes()+b'changed')
                identifier=self.doc.document_id
                atomic_write(store.root/'technically_validated'/(identifier+'.json'),json_bytes(self.doc.model_dump()))
                with patch.object(store,'_launch',side_effect=AssertionError('Never reextract corrupted artifacts')):
                    result=store.process(self.fixture.path,self.sha)
                self.assertEqual(result['phase'],'artifact_error')
                self.assertFalse((store.root/'technically_validated'/(identifier+'.json')).exists())
                self.assertTrue(list((store.root/'history'/identifier).glob('*.json')))

    def test_incompatible_checkpoint_is_not_reset(self):
        with patch.object(self.store,'_launch',side_effect=self.successful_launch):self.run_store()
        with patch(MODULE+'.compatibility',return_value={'changed':'engine'}),self.assertRaisesRegex(ValueError,'incompatible'):
            self.run_store()

    def publish_fixture(self,*,block=False,table=True):
        # Isolated publication tests, assuming upstream blockers absent. Real
        # MEDIS-33 artifacts retain them and cannot be admitted before MEDIS-35.
        artifact=self.artifact(self.root/'draft',block=block,table=table)
        baseline=artifact['documents'][0]
        return baseline,artifact,self.store._publish_document(baseline,artifact,self.sha)

    def test_fallback_warning_and_manual_transcription_automatically_revalidated(self):
        baseline,artifact,result=self.publish_fixture()
        self.assertTrue(result['technically_validated'])
        corrected=baseline.model_copy(deep=True);corrected.sections[0].content[0].text='Transcription différente : 12 mg si condition.'
        path=self.store.root/'corrected'/(baseline.document_id+'.json');atomic_write(path,json_bytes(corrected.model_dump()))
        before=path.read_bytes();result=self.store._publish_document(baseline,artifact,self.sha)
        self.assertTrue(result['technically_validated']);self.assertEqual(path.read_bytes(),before)
        issues=json.loads(Path(result['anomalies_path']).read_text())['issues']
        self.assertTrue(any(i['code']=='manual_transcription' and not i['blocking'] for i in issues))
        self.assertTrue(any(i['code']=='adverse_fallback' and not i['blocking'] for i in issues))
        original_sha=hashlib.sha256(json_bytes(baseline.model_dump(mode='json'))).hexdigest()
        self.assertTrue((self.store.root/'history'/baseline.document_id/(original_sha+'.json')).exists())
        self.assertGreaterEqual(len(list((self.store.root/'history'/baseline.document_id).glob('*.json'))),4)

    def test_qualification_blocker_cannot_be_edited_away(self):
        baseline,artifact,result=self.publish_fixture(block=True)
        corrected=baseline.model_copy(deep=True);corrected.sections[0].content[0].text='Edited'
        atomic_write(self.store.root/'corrected'/(baseline.document_id+'.json'),json_bytes(corrected.model_dump()))
        result=self.store._publish_document(baseline,artifact,self.sha)
        self.assertFalse(result['technically_validated'])
        self.assertTrue(any(i['code']=='qualification_review_required' and i['blocking'] for i in json.loads(Path(result['anomalies_path']).read_text())['issues']))

    def test_optional_section_identity_table_and_order_deletions_rejected(self):
        baseline,artifact,_=self.publish_fixture()
        baseline.sections.append(Section(number='11',title='Dosimétrie',content=[Text(text='Optional')]))
        for mutation in ('optional','order','status','fallback'):
            c=baseline.model_copy(deep=True)
            if mutation=='optional':c.sections=c.sections[:-1]
            elif mutation=='order':c.sections[0],c.sections[1]=c.sections[1],c.sections[0]
            elif mutation=='status':c.status_assertions=[]
            else:next(s for s in c.sections if s.number=='4.8').content=[Text(text='Replacement text')]
            atomic_write(self.store.root/'corrected'/(baseline.document_id+'.json'),json_bytes(c.model_dump()))
            self.assertFalse(self.store._publish_document(baseline,artifact,self.sha)['technically_validated'])

    def test_missing_manual_input_and_changed_png_stay_blocking(self):
        baseline,artifact,_=self.publish_fixture()
        corrected=self.store.root/'corrected'/(baseline.document_id+'.json')
        atomic_write(corrected,json_bytes(baseline.model_dump()))
        self.assertTrue(self.store._publish_document(baseline,artifact,self.sha)['technically_validated'])
        corrected.unlink()
        self.assertFalse(self.store._publish_document(baseline,artifact,self.sha)['technically_validated'])
        c=baseline.model_copy(deep=True)
        # A technically valid different PNG does not prove PDF completeness.
        from PIL import Image
        from io import BytesIO
        buf=BytesIO();Image.new('RGB',(3,3),'black').save(buf,format='PNG')
        path,_=publish_png(self.root/'manual-images',buf.getvalue())
        next(s for s in c.sections if s.number=='4.8').content=[TableImage(image_path=str(path))]
        atomic_write(corrected,json_bytes(c.model_dump()))
        self.assertFalse(self.store._publish_document(baseline,artifact,self.sha)['technically_validated'])

    def test_revalidate_checks_correction_without_extracting_or_writing_source(self):
        before=self.fixture.path.read_bytes()
        with patch.object(self.store,'_launch',side_effect=self.successful_launch):self.run_store()
        atomic_write(self.store.root/'corrected'/(self.doc.document_id+'.json'),json_bytes(self.doc.model_dump()))
        with patch.object(self.store,'_launch',side_effect=AssertionError('Quality only')):
            self.assertEqual(self.store.revalidate(self.sha)['phase'],'completed')
        self.assertEqual(self.fixture.path.read_bytes(),before)

    def test_only_specific_resolution_clears_a_source_error(self):
        artifact=self.artifact(self.root/'draft',block=False)
        baseline=artifact['documents'][0]
        baseline.sections[0].content[0].text=''
        artifact['diagnostics']=[dict(code='empty_text',message='Empty',blocking=True,section='1',content_index=0)]
        self.assertFalse(self.store._publish_document(baseline,artifact,self.sha)['technically_validated'])
        corrected=baseline.model_copy(deep=True);corrected.sections[0].content[0].text='Restored transcription'
        atomic_write(self.store.root/'corrected'/(baseline.document_id+'.json'),json_bytes(corrected.model_dump()))
        self.assertTrue(self.store._publish_document(baseline,artifact,self.sha)['technically_validated'])
        artifact['diagnostics'].append(dict(code='table_capture_failed',blocking=True,message='Cannot establish source capture completeness'))
        self.assertFalse(self.store._publish_document(baseline,artifact,self.sha)['technically_validated'])

    def test_failed_capture_warning_without_image_is_not_reblocked_by_workflow(self):
        artifact=self.artifact(self.root/'failed-capture',block=False,extra_issues=[
            dict(code='table_capture_failed',blocking=False,message='PNG failure; native text retained'),
            dict(code='adverse_fallback',blocking=False,message='Native text retained',section='4.8',image_path=None)])
        result=self.store._publish_document(artifact['documents'][0],artifact,self.sha)
        self.assertTrue(result['technically_validated'])

    def test_same_png_bytes_at_new_path_do_not_change_source_evidence(self):
        baseline,artifact,_=self.publish_fixture()
        corrected=baseline.model_copy(deep=True)
        copy=self.root/'copied.png';copy.write_bytes(test_bdpm_rcp_sections.PNG)
        next(s for s in corrected.sections if s.number=='4.8').content=[TableImage(image_path=str(copy))]
        path=self.store.root/'corrected'/(baseline.document_id+'.json');atomic_write(path,json_bytes(corrected.model_dump()))
        self.assertTrue(self.store._publish_document(baseline,artifact,self.sha)['technically_validated'])

    def test_actual_worker_inherits_lock_and_quality_resume_keeps_raw(self):
        before=self.fixture.path.read_bytes()
        original=subprocess.run
        with patch(MODULE+'.subprocess.run',wraps=original) as launch:
            state=self.run_store(timeout=30)
        self.assertEqual(state['phase'],'completed')
        self.assertEqual(len(launch.call_args.kwargs['pass_fds']),1)
        self.assertEqual(state['attempts'][0]['returncode'],0)
        with patch.object(self.store,'_launch',side_effect=AssertionError('No worker on quality resume')):
            self.assertEqual(self.store.revalidate(self.sha)['phase'],'completed')
        self.assertEqual(self.fixture.path.read_bytes(),before)

    def test_manual_intent_survives_crash_after_current_json_publication(self):
        baseline,artifact,_=self.publish_fixture()
        corrected=baseline.model_copy(deep=True);corrected.sections[0].content[0].text='Manual version'
        path=self.store.root/'corrected'/(baseline.document_id+'.json');atomic_write(path,json_bytes(corrected.model_dump()))
        original=atomic_write
        def interrupt(destination,content,**kwargs):
            original(destination,content,**kwargs)
            if destination.parent.name=='technically_validated':raise KeyboardInterrupt()
        with patch(MODULE+'.atomic_write',side_effect=interrupt),self.assertRaises(KeyboardInterrupt):
            self.store._publish_document(baseline,artifact,self.sha)
        path.unlink()
        result=self.store._publish_document(baseline,artifact,self.sha)
        self.assertFalse(result['technically_validated'])
        self.assertFalse((self.store.root/'technically_validated'/(baseline.document_id+'.json')).exists())
        self.assertTrue(any(i['code']=='manual_correction_missing' for i in json.loads(Path(result['anomalies_path']).read_text())['issues']))


    def assert_not_admitted(self, result):
        self.assertTrue(result['technically_validated'])
        self.assertEqual(result['medical_fidelity'], 'not_certified')
        self.assertEqual(result['admission'], 'not_admitted')
        self.assertNotIn('validated', result)
        identifier=result['document_id']
        technical=self.store.root/'technically_validated'/(identifier+'.json')
        self.assertEqual(digest(technical), result['candidate_sha256'])
        self.assertFalse((self.store.root/'validated'/(identifier+'.json')).exists())
        for path in (Path(result['anomalies_path']), self.store.root/'.ema-units'/(identifier+'.json')):
            metadata=json.loads(path.read_text())
            self.assertTrue(metadata['technically_validated'])
            self.assertEqual(metadata['medical_fidelity'], 'not_certified')
            self.assertEqual(metadata['admission'], 'not_admitted')
        # The medical JSON contract itself remains unchanged.
        EmaDocument.model_validate_json(technical.read_bytes())

    def test_technical_and_manual_publication_are_explicitly_not_admitted(self):
        def launch(catalog,sha,folder,review,timeout,fd):
            self.artifact(folder,block=False,table=True)
            return subprocess.CompletedProcess([],0)
        with patch.object(self.store,'_launch',side_effect=launch):state=self.run_store()
        self.assert_not_admitted(state['results'][0])
        artifact=load_draft(self.store.root/state['artifact_folder'],state['artifact_manifest_sha256'],self.sha)
        baseline=artifact['documents'][0]
        corrected=baseline.model_copy(deep=True)
        corrected.sections[0].content[0].text='Transcription différente : 12 mg si condition.'
        atomic_write(self.store.root/'corrected'/(baseline.document_id+'.json'), json_bytes(corrected.model_dump()))
        with patch.object(self.store,'_launch',side_effect=AssertionError('No extraction')):
            state=self.store.revalidate(self.sha)
        self.assert_not_admitted(state['results'][0])
        checkpoint=json.loads((self.store.root/'.ema-state'/(self.sha+'.json')).read_text())
        self.assertEqual(checkpoint,state)
        self.assertEqual(len(state['attempts']),1)
        self.assertEqual(json.loads((self.store.root/'technically_validated'/(baseline.document_id+'.json')).read_text()),
                         corrected.model_dump(mode='json'))

    def test_legacy_ema_pointer_is_archived_without_touching_html(self):
        baseline,artifact,_=self.publish_fixture()
        legacy=self.store.root/'validated'/(baseline.document_id+'.json')
        old=json_bytes(baseline.model_dump())
        atomic_write(legacy,old)
        html=self.store.root/'validated'/'BDPM-RCP-60000001.json'
        atomic_write(html,b'HTML untouched')
        result=self.store._publish_document(baseline,artifact,self.sha)
        self.assert_not_admitted(result)
        self.assertEqual(html.read_bytes(),b'HTML untouched')
        self.assertEqual((self.store.root/'history'/baseline.document_id/(hashlib.sha256(old).hexdigest()+'.json')).read_bytes(),old)

    def concurrent_quality(self, first_is_process):
        # Real flock, two independent store instances, deterministic overlap.
        if not first_is_process:
            with patch.object(self.store,'_launch',side_effect=self.successful_launch):self.run_store()
        peer=EmaSectionStore(self.store.root)
        publishing=Event();release=Event();waiting=Event()
        original=self.store._publish_document
        def pause(*args):
            publishing.set()
            if not release.wait(10):raise AssertionError('Publication release timed out')
            return original(*args)
        @contextmanager
        def observed_lock(root):
            if publishing.is_set():waiting.set()
            with workspace_lock(root) as fd:yield fd
        with patch(MODULE+'.workspace_lock',side_effect=observed_lock), \
             patch.object(self.store,'_publish_document',side_effect=pause), \
             patch.object(self.store,'_launch',side_effect=self.successful_launch) as launch, \
             patch.object(peer,'_launch',side_effect=AssertionError('No duplicate extraction')), \
             ThreadPoolExecutor(max_workers=2) as pool:
            first=pool.submit(self.run_store if first_is_process else self.store.revalidate,
                              *(() if first_is_process else (self.sha,)))
            try:
                self.assertTrue(publishing.wait(10))
                second=pool.submit(peer.revalidate,self.sha)
                self.assertTrue(waiting.wait(10))
                self.assertFalse(second.done())
            finally:release.set()
            a=first.result(timeout=10);b=second.result(timeout=10)
            self.assertEqual(launch.call_count,1 if first_is_process else 0)
        self.assertEqual((a['phase'],b['phase']),('completed','completed'))
        self.assertEqual(len(b['quality_attempts']),2 if first_is_process else 3)
        self.assertTrue(all(q['status']=='checked' for q in b['quality_attempts']))
        self.assertEqual(len(b['attempts']),1)
        self.assertEqual(a['artifact_manifest_sha256'],b['artifact_manifest_sha256'])
        final=json.loads((self.store.root/'.ema-state'/(self.sha+'.json')).read_text())
        self.assertEqual(final,b)
        self.assertEqual(final['results'][0]['admission'],'not_admitted')
        self.assertFalse((self.store.root/'technically_validated'/(self.doc.document_id+'.json')).exists())

    def test_two_concurrent_revalidations_keep_both_quality_attempts(self):
        self.concurrent_quality(first_is_process=False)

    def test_revalidation_during_process_waits_and_reuses_completed_artifact(self):
        self.concurrent_quality(first_is_process=True)

    def test_revalidation_reads_latest_checkpoint_and_review_only_after_lock(self):
        with patch.object(self.store,'_launch',side_effect=self.successful_launch):state=self.run_store()
        waiting=Event()
        @contextmanager
        def observed_lock(root):
            waiting.set()
            with workspace_lock(root) as fd:yield fd
        review=self.store.root/'inputs'/(state['review_sha256']+'.json')
        original_review=review.read_bytes()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with workspace_lock(self.store.root), patch(MODULE+'.workspace_lock',side_effect=observed_lock), \
                 patch.object(self.store,'_launch',side_effect=AssertionError('No extraction')):
                # This transient inconsistent input is invisible to a locked reader.
                review.write_bytes(b'{}')
                future=pool.submit(self.store.revalidate,self.sha)
                try:
                    self.assertTrue(waiting.wait(10))
                    self.assertFalse(future.done())
                    state['max_attempts']=7
                    self.store._save(state)
                finally:review.write_bytes(original_review)
            result=future.result(timeout=10)
        self.assertEqual(result['max_attempts'],7)
        self.assertEqual(len(result['quality_attempts']),2)
        self.assertEqual(len(result['attempts']),1)
        self.assertEqual(result['review_sha256'],state['review_sha256'])

    def test_revalidation_still_refuses_corrupted_review_without_reset(self):
        with patch.object(self.store,'_launch',side_effect=self.successful_launch):state=self.run_store()
        checkpoint=self.store.root/'.ema-state'/(self.sha+'.json');before=checkpoint.read_bytes()
        review=self.store.root/'inputs'/(state['review_sha256']+'.json')
        review.write_text('{}')
        with self.assertRaisesRegex(ValueError,'Review input SHA mismatch'):
            self.store.revalidate(self.sha)
        self.assertEqual(checkpoint.read_bytes(),before)

    def test_notice_and_annex_context_cannot_be_removed_renamed_or_swapped(self):
        baseline,artifact,_=self.publish_fixture(table=False)
        baseline.sections.extend([
            Section(number=None,title='Notice',content=[Text(text='Texte patient')]),
            Section(number=None,title='Annexes',content=[Text(text='Texte annexe')])])
        self.assertTrue(self.store._publish_document(baseline,artifact,self.sha)['technically_validated'])
        for mutation in ('remove','rename','swap'):
            with self.subTest(mutation=mutation):
                corrected=baseline.model_copy(deep=True)
                if mutation=='remove':corrected.sections.pop(-2)
                elif mutation=='rename':corrected.sections[-2].title='Autre contexte'
                else:corrected.sections[-1],corrected.sections[-2]=corrected.sections[-2],corrected.sections[-1]
                atomic_write(self.store.root/'corrected'/(baseline.document_id+'.json'),json_bytes(corrected.model_dump()))
                result=self.store._publish_document(baseline,artifact,self.sha)
                self.assertFalse(result['technically_validated'])
                self.assertTrue(any(i['code']=='documentary_context_changed' for i in json.loads(Path(result['anomalies_path']).read_text())['issues']))

    def test_another_raw_requires_explicit_review_without_deleting_current_cis(self):
        baseline,artifact,result=self.publish_fixture(table=False)
        current=self.store.root/'technically_validated'/(baseline.document_id+'.json')
        before=current.read_bytes()
        with self.assertRaisesRegex(ValueError,'another RAW version'):
            self.store._publish_document(baseline,artifact,'b'*64)
        self.assertEqual(current.read_bytes(),before)


    def test_notice_subheadings_and_annex_headings_preserve_structure(self):
        baseline,artifact,_=self.publish_fixture(table=False)
        baseline.sections.extend([
            Section(number=None,title='Notice',content=[Heading(text='1. Avant utilisation'),Text(text='Ne pas utiliser si allergie.'),
                Heading(text='2. Utilisation'),Text(text='Dose source.')]),
            Section(number=None,title='Annexes',content=[Heading(text='Conditions de délivrance'),Text(text='Texte annexe'),
                Heading(text='Autres conditions'),Text(text='Autre texte')])])
        for mutation in ('demote','remove','number','move','annex_move'):
            with self.subTest(mutation=mutation):
                corrected=baseline.model_copy(deep=True);notice=corrected.sections[-2]
                if mutation=='demote':notice.content[0]=Text(text=notice.content[0].text)
                elif mutation=='remove':notice.content.pop(0)
                elif mutation=='number':notice.content[0].text='3. Avant utilisation'
                elif mutation=='move':notice.content[0],notice.content[2]=notice.content[2],notice.content[0]
                else:
                    annex=corrected.sections[-1];annex.content[0],annex.content[2]=annex.content[2],annex.content[0]
                atomic_write(self.store.root/'corrected'/(baseline.document_id+'.json'),json_bytes(corrected.model_dump()))
                result=self.store._publish_document(baseline,artifact,self.sha)
                self.assertFalse(result['technically_validated'])
                self.assertTrue(any(i['code']=='documentary_heading_changed' and i['blocking']
                    for i in json.loads(Path(result['anomalies_path']).read_text())['issues']))
        corrected=baseline.model_copy(deep=True)
        corrected.sections[-2].content[0].text='1. Avant utilisation : transcription relue'
        corrected.sections[-2].content[1].text='Transcription médicale différente : ne pas dépasser 12 mg si condition.'
        corrected.sections[-1].content[0].text='Conditions de délivrance : titre relu'
        path=self.store.root/'corrected'/(baseline.document_id+'.json')
        atomic_write(path,json_bytes(corrected.model_dump()));before=path.read_bytes()
        result=self.store._publish_document(baseline,artifact,self.sha)
        self.assert_not_admitted(result)
        self.assertEqual(path.read_bytes(),before)

    def test_pagination_warning_and_adverse_fallback_survive_quality_resume_and_correction(self):
        warning=dict(code='page_number_excluded',blocking=False,message='Verified recurring footer',
            page=1,source_index=0,text='1',raw_sha256=self.sha)
        self.doc.sections.append(Section(number=None,title='Notice',content=[Heading(text='1. Information'),Text(text='Texte patient')]))
        def launch(catalog,sha,folder,review,timeout,fd):
            self.artifact(folder,block=False,table=True,extra_issues=[warning])
            return subprocess.CompletedProcess([],0)
        with patch.object(self.store,'_launch',side_effect=launch) as extract:
            first=self.run_store()
        self.assertEqual(extract.call_count,1)
        artifact=load_draft(self.store.root/first['artifact_folder'],first['artifact_manifest_sha256'],self.sha)
        corrected=artifact['documents'][0].model_copy(deep=True)
        corrected.sections[-1].content[1].text='Texte patient relu, 12 mg si condition.'
        correction=self.store.root/'corrected'/(corrected.document_id+'.json')
        atomic_write(correction,json_bytes(corrected.model_dump()));before=correction.read_bytes()
        with patch.object(self.store,'_launch',side_effect=AssertionError('Quality only')):
            second=self.store.revalidate(self.sha)
        self.assertEqual(len(second['attempts']),1)
        self.assertEqual(len(second['quality_attempts']),2)
        self.assertEqual(first['artifact_manifest_sha256'],second['artifact_manifest_sha256'])
        self.assertEqual(before,correction.read_bytes())
        self.assert_not_admitted(second['results'][0])
        report=json.loads(Path(second['results'][0]['anomalies_path']).read_text())
        self.assertIn(warning,report['issues'])
        self.assertTrue(any(i['code']=='adverse_fallback' and not i['blocking'] for i in report['issues']))

    def test_ambiguous_footer_cannot_be_resolved_by_editing_notice(self):
        baseline,artifact,_=self.publish_fixture(table=False)
        baseline.sections.append(Section(number=None,title='Notice',content=[Heading(text='1. Information'),Text(text='Patient')]))
        artifact['diagnostics'].append(dict(code='page_number_candidate',message='Ambiguous source footer',blocking=True,page=1))
        corrected=baseline.model_copy(deep=True);corrected.sections[-1].content[1].text='Texte corrigé'
        atomic_write(self.store.root/'corrected'/(baseline.document_id+'.json'),json_bytes(corrected.model_dump()))
        result=self.store._publish_document(baseline,artifact,self.sha)
        self.assertFalse(result['technically_validated'])
        self.assertTrue(any(i['code']=='page_number_candidate' and i['blocking']
            for i in json.loads(Path(result['anomalies_path']).read_text())['issues']))


    def test_repeated_notice_contexts_cannot_be_swapped(self):
        baseline,artifact,_=self.publish_fixture(table=False)
        baseline.sections.extend([
            Section(number=None,title='Notice',content=[Heading(text='1. Information'),Text(text='Produit A')]),
            Section(number=None,title='Notice',content=[Heading(text='1. Information'),Text(text='Produit B')])])
        corrected=baseline.model_copy(deep=True)
        corrected.sections[-2],corrected.sections[-1]=corrected.sections[-1],corrected.sections[-2]
        atomic_write(self.store.root/'corrected'/(baseline.document_id+'.json'),json_bytes(corrected.model_dump()))
        result=self.store._publish_document(baseline,artifact,self.sha)
        self.assertFalse(result['technically_validated'])
        self.assertTrue(any(i['code']=='documentary_context_changed' and i['blocking']
            for i in json.loads(Path(result['anomalies_path']).read_text())['issues']))


    def test_documentary_tail_and_entire_content_deletions_are_blocking(self):
        source,artifact,_=self.publish_fixture(table=False)
        for title in ('Notice','Annexes'):
            for last_heading in (False,True):
                baseline=source.model_copy(deep=True)
                baseline.sections.append(Section(number=None,title=title,content=[
                    Heading(text='1. Information'),Text(text='Ne pas dépasser 10 mg si condition.'),
                    Heading(text='2. Autres informations'),
                    Heading(text='3. Dernière sous-rubrique') if last_heading else Text(text='Dernière note à conserver.')]))
                for mutation in ('last','last_two','blank_last','all_content','blank_all','entire_section'):
                    with self.subTest(title=title,last_heading=last_heading,mutation=mutation):
                        corrected=baseline.model_copy(deep=True)
                        if mutation=='last':corrected.sections[-1].content.pop()
                        elif mutation=='last_two':del corrected.sections[-1].content[-2:]
                        elif mutation=='blank_last':corrected.sections[-1].content[-1].text=' '
                        elif mutation=='blank_all':
                            for item in corrected.sections[-1].content:item.text=' '
                        elif mutation=='all_content':corrected.sections[-1].content.clear()
                        else:corrected.sections.pop()
                        path=self.store.root/'corrected'/(baseline.document_id+'.json')
                        atomic_write(path,json_bytes(corrected.model_dump()));before=path.read_bytes()
                        result=self.store._publish_document(baseline,artifact,self.sha)
                        self.assertFalse(result['technically_validated'])
                        expected=('source_section_missing' if mutation=='entire_section' else
                                  'empty_text' if mutation in ('blank_last','blank_all') else 'content_layout_changed')
                        issues=json.loads(Path(result['anomalies_path']).read_text())['issues']
                        self.assertTrue(any(i['code']==expected and i['blocking'] for i in issues))
                        if mutation=='all_content':
                            self.assertTrue(any(i['code']=='empty_section' and i['blocking'] for i in issues))
                        self.assertEqual(path.read_bytes(),before)
                        self.assertFalse((self.store.root/'technically_validated'/(baseline.document_id+'.json')).exists())
                corrected=baseline.model_copy(deep=True)
                corrected.sections[-1].content[1].text='Transcription relue : ne pas dépasser 12 mg si condition.'
                path=self.store.root/'corrected'/(baseline.document_id+'.json')
                atomic_write(path,json_bytes(corrected.model_dump()))
                self.assert_not_admitted(self.store._publish_document(baseline,artifact,self.sha))

    def test_pdf_url_must_belong_to_the_document_cis_acquisition(self):
        # Same immutable RAW, two valid URLs, but each acquisition has its own CIS.
        other_url='https://ema.europa.eu/other-valid-source.pdf'
        with closing(sqlite3.connect(self.fixture.path)) as db,db:
            db.execute('INSERT INTO bdpm_rcp_acquisition VALUES (2,?,?,?)',('s',other_url,self.sha))
            db.execute('UPDATE bdpm_rcp_association SET acquisition_id=2 WHERE cis=?',('60000002',))
        _,self.provenance=read_ema_source(self.fixture.path,self.sha)
        baseline,artifact,result=self.publish_fixture(table=False)
        self.assert_not_admitted(result)
        self.assertIn(other_url,{a['source_url'] for a in artifact['manifest']['qualification']['acquisitions']})
        wrong=baseline.model_copy(update={'source_url':other_url},deep=True)
        result=self.store._publish_document(wrong,artifact,self.sha)
        self.assertFalse(result['technically_validated'])
        self.assertTrue(any(i['code']=='source_metadata_mismatch' and i['blocking']
            for i in json.loads(Path(result['anomalies_path']).read_text())['issues']))
        self.assertFalse((self.store.root/'technically_validated'/(baseline.document_id+'.json')).exists())
        other=artifact['documents'][1].model_copy(update={'source_url':other_url},deep=True)
        self.assert_not_admitted(self.store._publish_document(other,artifact,self.sha))
        self.assertEqual(baseline.sections,other.sections)
        self.assertEqual(baseline.raw_path,other.raw_path)
