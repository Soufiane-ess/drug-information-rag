"""Independent evidence is a diagnostic, never a fidelity/admission certificate."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from contextlib import nullcontext
from unittest.mock import patch

from tests.support.medis35 import (
    difference, historical, literal, measured, poppler_pages, projected_text, projection_audit, sample_records,
    catalogue_projection_checks, internal_reference_checks,
    capture_padding_findings,
)
from tests.support.medis35_report import boundary_findings
from drug_data_sync.bdpm.rcp_ema_qualification import EmaDocument
from drug_data_sync.bdpm.rcp_sections import Section, Text


class IndependentAuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)

    def test_literal_probe_preserves_numbers_units_negations_and_conditions(self):
        self.assertTrue(literal('Dose : 10\u00a0mg si absence de fièvre.', '10 mg si absence de fièvre'))
        for text in ('110 mg si absence de fièvre','10 µg si absence de fièvre',
                     '10 mg si présence de fièvre','10 mg sans condition'):
            self.assertFalse(literal(text,'10 mg si absence de fièvre'))
        self.assertTrue(literal('Valeur 10⁹/L','10⁹/L'))
        self.assertFalse(literal('Valeur 110⁹/L','10⁹/L'))

    def test_equal_token_counts_are_never_named_fidelity(self):
        value=difference('Ne pas utiliser si allergie.','si allergie Ne pas utiliser .')
        self.assertEqual(value['status'],'token_counts_equal_not_fidelity')
        self.assertNotIn('admitted',value)
        self.assertEqual(difference('ne pas prendre 10 mg','prendre 10 mg')['missing'],{'ne':1,'pas':1})

    def test_independent_bbox_parser_preserves_page_and_word_locations(self):
        path=self.root/'ref.xhtml'
        path.write_text('<html xmlns="http://www.w3.org/1999/xhtml"><body><doc>'
            '<page width="100" height="200"><flow><block><line>'
            '<word xMin="1" yMin="2" xMax="30" yMax="12">10</word>'
            '<word xMin="32" yMin="2" xMax="45" yMax="12">mg</word>'
            '</line></block></flow></page><page width="100" height="200"/></doc></body></html>')
        pages=poppler_pages(path)
        self.assertEqual(len(pages),2)
        self.assertEqual(pages[0]['words'][0],dict(text='10',bbox=[1.,2.,30.,12.]))
        self.assertFalse(pages[1]['words'])

    def test_sample_cap_duplicates_and_path_injection_are_refused(self):
        path=self.root/'sample.json'
        for records in ([],[dict(name='a',raw_sha256=f'{n:064x}') for n in range(21)],
                        [dict(name='a',raw_sha256='a'*64)]*2,
                        [dict(name='../escape',raw_sha256='a'*64)]):
            path.write_text(json.dumps(dict(documents=records)))
            with self.assertRaises(ValueError):sample_records(path)
        records=[dict(name=f'case-{n}',raw_sha256=f'{n:064x}') for n in range(20)]
        path.write_text(json.dumps(dict(documents=records)))
        self.assertEqual(sample_records(path), records)

    def test_native_residual_is_flagged_even_when_capture_exists(self):
        doc=EmaDocument(document_id='EMA-RCP-60000001',cis='60000001',source_url='local',raw_path='local',
            cis_associations=['60000001'],sections=[Section(number='4.2',title='Posologie',content=[Text(text='Dose 10 mg')])])
        identifier=doc.document_id
        artifact=dict(documents=[doc],manifest=dict(qualification=dict(
            units=[dict(unit_id=identifier,start=0,end=1)],
            source_lines=[dict(page=1,text='Dose 10 mg ne pas utiliser si allergie',bbox=[10,10,100,20])])),
            captures=[],diagnostics=[])
        value=projection_audit(artifact)[0]
        self.assertGreater(value['missing_tokens'],0)
        self.assertEqual(value['admission'],'not_admitted')
        self.assertEqual(value['medical_fidelity'],'not_certified')
        self.assertIn('ne',value['missing'])

    def test_page_number_accounting_requires_exact_source_trace(self):
        doc=EmaDocument(document_id='EMA-RCP-60000001',cis='60000001',source_url='local',raw_path='local',
            cis_associations=['60000001'],sections=[Section(number='4.2',title='Posologie',content=[Text(text='Dose 10 mg')])])
        sha='a'*64
        line=dict(page=3,text='3',bbox=[295,796,300,805])
        artifact=dict(documents=[doc],manifest=dict(qualification=dict(raw_sha256=sha,
            source_lines=[dict(page=3,text='Dose 10 mg',bbox=[40,80,300,92]),line])),captures=[],
            diagnostics=[dict(code='page_number_excluded',blocking=False,source_index=1,
                raw_sha256=sha,page=3,text='3',native_bbox=line['bbox'])])
        result=projection_audit(artifact)[0]
        self.assertEqual(result['missing_tokens'],0)
        self.assertEqual(result['traced_page_number_exclusions'],1)
        artifact['diagnostics'][0]['text']='10'
        with self.assertRaisesRegex(ValueError,'exclusion trace'):projection_audit(artifact)

    def test_historical_hash_checked_before_comparison(self):
        (self.root/'results').mkdir();(self.root/'artifacts').mkdir()
        sha='a'*64;payload='b'*64
        (self.root/'results'/(sha+'.json')).write_text(json.dumps(dict(artifact_sha256=payload)))
        (self.root/'artifacts'/(payload+'.json')).write_text('{"units":[]}')
        with self.assertRaisesRegex(ValueError,'Historical artifact SHA mismatch'):historical(self.root,sha)

    def test_only_structural_heading_punctuation_can_be_accounted_without_content(self):
        doc=EmaDocument(document_id='EMA-RCP-60000001',cis='60000001',source_url='local',raw_path='local',
            cis_associations=['60000001'],sections=[Section(number='4.2',title='Posologie et mode d’administration',content=[Text(text='Ne pas dépasser 10.5 mg si absence de fièvre.')])])
        line=dict(page=1,text='4.2. Posologie et mode d’administration',bbox=[10,10,500,20])
        trace=dict(code='heading_punctuation_normalized',blocking=False,source_index=0,page=1,
            text=line['text'],native_bbox=line['bbox'],input_text=line['text'],
            normalized_text='4.2 Posologie et mode d’administration')
        artifact=dict(documents=[doc],manifest=dict(qualification=dict(source_lines=[line,
            dict(page=1,text=doc.sections[0].content[0].text,bbox=[10,30,500,40])])),captures=[],diagnostics=[trace])
        self.assertEqual(projection_audit(artifact)[0]['missing_tokens'],0)
        doc.sections[0].content[0].text='Ne pas dépasser 105 mg si absence de fièvre.'
        self.assertGreater(projection_audit(artifact)[0]['missing_tokens'],0)
        trace['normalized_text']='4.2'
        with self.assertRaisesRegex(ValueError,'normalization result'):projection_audit(artifact)

    def test_typography_trace_preserves_spaces_and_rejects_changed_values(self):
        doc=EmaDocument(document_id='EMA-RCP-60000001',cis='60000001',source_url='local',raw_path='local',
            cis_associations=['60000001'],sections=[Section(number='4.2',title='Posologie',content=[Text(text='10⁹/L')])])
        line=dict(page=1,text='109/L ',bbox=[10,30,100,40])
        trace=dict(code='typography_normalized',blocking=False,source_index=0,page=1,text=line['text'],native_bbox=line['bbox'],
            fragments=[dict(text='10',script='normal'),dict(text='9',script='superscript'),dict(text='/L',script='normal'),dict(text=' ',script='normal')],normalized_text='10⁹/L ')
        artifact=dict(documents=[doc],manifest=dict(qualification=dict(source_lines=[line])),captures=[],diagnostics=[trace])
        self.assertEqual(projection_audit(artifact)[0]['missing_tokens'],0)
        trace['normalized_text']='10³/L'
        with self.assertRaisesRegex(ValueError,'normalization result'):projection_audit(artifact)

    def test_figure_accounting_requires_source_trace_and_does_not_hide_other_losses(self):
        doc=EmaDocument(document_id='EMA-RCP-60000001',cis='60000001',source_url='local',raw_path='local',
            cis_associations=['60000001'],sections=[Section(number='4.2',title='Posologie',content=[Text(text='10 mg')])])
        line=dict(page=1,text='Figure A : illustration',bbox=[10,30,100,40]);sha='a'*64
        trace=dict(code='figure_content_excluded',blocking=False,source_index=0,page=1,text=line['text'],
            native_bbox=line['bbox'],raw_sha256=sha)
        artifact=dict(documents=[doc],manifest=dict(qualification=dict(raw_sha256=sha,source_lines=[line,
            dict(page=1,text='Ne pas dépasser 10 mg',bbox=[10,50,100,60])])),captures=[],diagnostics=[trace])
        result=projection_audit(artifact)[0]
        self.assertEqual(result['traced_figure_content_exclusions'],1)
        self.assertIn('Ne',result['missing'])
        trace['raw_sha256']='b'*64
        with self.assertRaisesRegex(ValueError,'exclusion trace'):projection_audit(artifact)

    def test_blank_span_bbox_is_explained_but_clipped_medical_text_is_not(self):
        def fragment(text,bbox):
            return dict(kind='text',text=text,block_index=0,line_index=0,locator=dict(bbox=bbox,native_bbox=bbox))
        fragments=[fragment('10 mg',[10,20,50,30]),fragment(' ',[50,15,55,30])]
        view=dict(page=1,fragments=fragments)
        artifact=dict(manifest=dict(qualification=dict(raw_sha256='a'*64,source_lines=[
            dict(page=1,native_line=0,text='10 mg ',bbox=[10,15,55,30])])),captures=[
            dict(page=1,bbox=[9,19,56,31],image_path='local.png')])
        with patch('tests.support.medis35.open_ema_pdf',return_value=nullcontext([view])):
            self.assertEqual(len(capture_padding_findings(artifact,self.root)),1)
            fragments[1]['text']='5'
            artifact['manifest']['qualification']['source_lines'][0]['text']='10 mg5'
            self.assertEqual(capture_padding_findings(artifact,self.root),[])

    def test_external_error_warning_and_success_are_distinct(self):
        for code,stderr in ((0,''),(0,'warning'),(1,'failed')):
            path=self.root/f'command-{code}-{bool(stderr)}.log'
            result=measured([sys.executable,'-c',f'import sys;sys.stderr.write({stderr!r});sys.exit({code})'],path)
            self.assertEqual(result['returncode'],code)
            self.assertEqual(bool(result['stderr_bytes']),bool(stderr))
            self.assertEqual(result['outcome'],'completed')

    def test_internal_rcp_reference_is_flagged_without_changing_boundaries(self):
        # Actual false splits found in YTRACIS p4, Kivexa p5, Tysabri p9/p32.
        for text in ('Résumé des Caractéristiques du Produit / notice du médicament à radiomarquer.',
                     'Résumé des Caractéristiques du Produit des médicaments contenant de la lamivudine et indiqués dans',
                     'résumé des caractéristiques du produit, soit de respecter une fenêtre thérapeutique d’au moins'):
            q=dict(units=[dict(kind='rcp',unit_id='candidate',start=0)],
                   source_lines=[dict(text=text,page=4,native_line=18)])
            before=json.dumps(q)
            result=boundary_findings(q)
            self.assertEqual(result[0]['code'],'suspect_reference_as_boundary')
            self.assertEqual(result[0]['status'],'review_required')
            self.assertEqual(json.dumps(q),before)
        q['source_lines'][0]['text']='RÉSUMÉ DES CARACTÉRISTIQUES DU PRODUIT'
        self.assertEqual(boundary_findings(q),[])

    def test_catalogue_cis_urls_shared_sections_and_notice_checks(self):
        import copy
        from drug_data_sync.bdpm.rcp_sections import Heading
        docs=[EmaDocument(document_id='EMA-RCP-'+cis,cis=cis,source_url=url,raw_path='local',
            cis_associations=['60000001','60000002'],sections=[Section(number=None,title='Notice',
                content=[Heading(text='1. Information'),Text(text='Texte patient')])])
            for cis,url in [('60000001','url-a'),('60000002','url-b')]]
        artifact=dict(documents=docs,manifest=dict(qualification=dict(
            acquisitions=[dict(id=1,source_url='url-a'),dict(id=2,source_url='url-b')],
            associations=[dict(cis='60000001',acquisition_id=1),dict(cis='60000002',acquisition_id=2)],
            spans=[dict(kind='notice')],source_lines=[])))
        self.assertTrue(all(catalogue_projection_checks(artifact).values()))
        for mutation,key in [('url','source_urls_associated_to_cis'),('cis','catalogue_cis_inventory'),
                             ('text','shared_pdf_sections_equal'),('notice','notice_context_retained')]:
            changed=copy.deepcopy(artifact)
            if mutation=='url':changed['documents'][0].source_url='url-b'
            elif mutation=='cis':changed['documents'].pop()
            elif mutation=='text':changed['documents'][0].sections[0].content[1].text='Autre texte'
            else:
                for doc in changed['documents']:doc.sections[0].title='Annexes'
            with self.subTest(mutation=mutation):self.assertFalse(catalogue_projection_checks(changed)[key])

    def test_internal_reference_requires_retained_text_and_no_boundary(self):
        text='Résumé des Caractéristiques du Produit / notice du médicament à radiomarquer.'
        doc=EmaDocument(document_id='EMA-RCP-60000001',cis='60000001',source_url='local',raw_path='local',
            cis_associations=['60000001'],sections=[Section(number='4.2',title='Posologie',content=[Text(text=text)])])
        q=dict(spans=[dict(start=0)],source_lines=[dict(page=1,text='Titre'),dict(page=4,text=text)])
        artifact=dict(documents=[doc],manifest=dict(qualification=q))
        self.assertTrue(all(internal_reference_checks(artifact,'ytracis').values()))
        q['spans'].append(dict(start=1))
        self.assertFalse(all(internal_reference_checks(artifact,'ytracis').values()))
        q['spans'].pop();doc.sections[0].content[0].text='Texte perdu'
        self.assertFalse(all(internal_reference_checks(artifact,'ytracis').values()))

    def test_external_timeout_is_bounded_and_recorded(self):
        result=measured([sys.executable,'-c','import time;time.sleep(10)'],self.root/'timeout.log',timeout=.1)
        self.assertEqual(result['outcome'],'timeout')
        self.assertNotEqual(result['returncode'],0)
        self.assertLess(result['seconds'],5)


class DifficultPdfTests(unittest.TestCase):
    """Synthetic edge cases are kept separate from coverage of real corpus PDFs."""
    def setUp(self):
        from tests.test_ema_pdf import CatalogueSourceTests
        self.fixture=CatalogueSourceTests();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)

    def install(self, raw):
        import hashlib
        import sqlite3
        from contextlib import closing
        sha=hashlib.sha256(raw).hexdigest()
        with closing(sqlite3.connect(self.fixture.path)) as db,db:
            db.execute('UPDATE bdpm_rcp_document_raw SET sha256=?,content=?',(sha,raw))
            db.execute('UPDATE bdpm_rcp_acquisition SET sha256=?',(sha,))
        return sha

    def test_encrypted_pdf_fails_closed(self):
        import pymupdf
        from drug_data_sync.bdpm.rcp_ema_pdf import open_ema_pdf, PdfReadError
        with pymupdf.open() as pdf:
            pdf.new_page().insert_text((30,50),'Encrypted source')
            raw=pdf.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256,user_pw='locked',owner_pw='owner')
        sha=self.install(raw)
        with self.assertRaises(PdfReadError):
            with open_ema_pdf(self.fixture.path,sha):self.fail('Encrypted reader must not escape')

    def test_image_only_pdf_is_not_silently_promoted_to_rcp(self):
        import pymupdf
        from tests.test_bdpm_rcp_sections import PNG
        from drug_data_sync.bdpm.rcp_ema_sections import project_ema_pdf
        with pymupdf.open() as pdf:
            pdf.new_page().insert_image(pymupdf.Rect(30,30,200,200),stream=PNG)
            raw=pdf.tobytes()
        import sqlite3
        from contextlib import closing
        sha=self.install(raw)
        for status,code in [('Autorisation active','figure_content_excluded'),
                            ('Autorisation retirée','withdrawn_ambiguous_content_excluded')]:
            with self.subTest(status=status):
                with closing(sqlite3.connect(self.fixture.path)) as db,db:
                    db.execute('UPDATE bdpm_cis_raw SET authorization_status=?',(status,))
                result=project_ema_pdf(self.fixture.path,sha,Path(self.tmp.name))
                self.assertTrue(result.documents)
                self.assertTrue(all(s.number is None for d in result.documents for s in d.sections))
                self.assertTrue(any(i['code']==code and not i['blocking'] for i in result.diagnostics))
                self.assertFalse(result.captures)
                self.assertEqual(result.manifest['qualification']['spans'][0]['kind'],'undetermined')
                self.assertEqual(result.manifest['publication'],'not_performed')

    def test_columns_and_rotation_preserve_content_as_text_or_png(self):
        import pymupdf
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.fixture.path)) as db, db:
            db.execute("UPDATE bdpm_cis_raw SET authorization_status='Autorisation active'")
        from drug_data_sync.bdpm.rcp_ema_sections import project_ema_pdf
        for rotation in (0,90):
            with self.subTest(rotation=rotation),pymupdf.open() as pdf:
                page=pdf.new_page(width=600,height=800)
                page.insert_text((30,40),'RÉSUMÉ DES CARACTÉRISTIQUES DU PRODUIT')
                page.insert_text((30,80),'4.2 Posologie et mode d’administration')
                page.insert_text((30,400),'Colonne gauche : ne pas utiliser si allergie.')
                page.insert_text((320,150),'Colonne droite : dose 10 mg.')
                page.set_rotation(rotation)
                raw=pdf.tobytes()
            result=project_ema_pdf(self.fixture.path,self.install(raw),Path(self.tmp.name)/str(rotation))
            text=' '.join(projected_text(d.model_dump(mode='json')) for d in result.documents)
            captured = [c for c in result.captures if c['evidence']=='native_order']
            if not rotation:
                self.assertTrue(captured)
            if captured:
                self.assertFalse(literal(text,'ne pas utiliser si allergie'))
                self.assertFalse(literal(text,'dose 10 mg'))
                self.assertTrue(any(i['code']=='native_order_captured' and not i['blocking']
                                    for i in result.diagnostics))
                self.assertTrue(all(Path(c['image_path']).is_file() for c in captured))
            else:
                self.assertTrue(literal(text,'ne pas utiliser si allergie'))
                self.assertTrue(literal(text,'dose 10 mg'))
            self.assertFalse(any(i['code']=='native_order_review' and i['blocking']
                                 for i in result.diagnostics))
