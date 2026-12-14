"""Local synthetic and bounded real-page regressions; no full corpus replay."""
from contextlib import closing
import hashlib
import sqlite3
from pathlib import Path
import unittest
from unittest.mock import patch

import pymupdf

from drug_data_sync.bdpm.rcp_ema_sections import (
    project_ema_pdf, ProjectionReview, TableZone, _ruled_table_boxes, _table_drawings,
)
from drug_data_sync.bdpm.rcp_ema_qualification import SourceLine, native_cleaning
from drug_data_sync.bdpm.rcp_sections import TableImage, Text
from tests import test_ema_sections as fixtures


class CapturePolicyTests(unittest.TestCase):
    def setUp(self):
        self.case=fixtures.ProjectionTests();self.case.setUp()
        self.addCleanup(self.case.doCleanups)

    def install(self,raw,withdrawn=False):
        sha=hashlib.sha256(raw).hexdigest()
        with closing(sqlite3.connect(self.case.fixture.path)) as db,db:
            db.execute('UPDATE bdpm_rcp_document_raw SET sha256=?,content=?',(sha,raw))
            db.execute('UPDATE bdpm_rcp_acquisition SET sha256=?',(sha,))
            status='Autorisation retirée' if withdrawn else 'Autorisation active'
            db.execute('UPDATE bdpm_cis_raw SET authorization_status=?',(status,))
        self.case.fixture.sha=sha
        return sha

    def project(self,review=None):
        return project_ema_pdf(self.case.fixture.path,self.case.fixture.sha,
                               Path(self.case.tmp.name),review=review)

    @staticmethod
    def text(result):
        return ' '.join(c.text for s in result.documents[0].sections for c in s.content if isinstance(c,Text))

    def test_isolated_unicode_letters_are_cleaned_without_changing_words_or_values(self):
        ls=[SourceLine(1,i,t,(10,i*20,20,i*20+10))
            for i,t in enumerate(['I','a','β','10 mg','Grade I','x = 2','1','II'])]
        self.assertEqual(set(native_cleaning(ls)),{0,1,2})

    def test_expanded_capture_keeps_independent_paragraph_text_in_its_section(self):
        review=self.case.install_rcp()
        # Force the broad *capture* context, leaving table membership untouched.
        def expand(box,page,lines):
            return box | pymupdf.Rect(49,450,551,482) if box.y0>300 else box
        with patch('drug_data_sync.bdpm.rcp_ema_sections._complete_table_notes',side_effect=expand):
            result=self.project()
        section=next(s for s in result.documents[0].sections if s.number=='4.8')
        self.assertTrue(any(isinstance(c,TableImage) for c in section.content))
        self.assertIn('Condition après le tableau',self.text(result))
        self.assertNotIn('Affections A',self.text(result))
        cap=next(c for c in result.captures if c['table_bbox'][1]>300)
        self.assertGreater(cap['bbox'][3],cap['table_bbox'][3])
        source=result.manifest['qualification']['source_lines']
        outside=next(i for i,l in enumerate(source) if 'Condition après' in l['text'])
        self.assertIn(outside,cap['source_indices'])
        self.assertNotIn(outside,cap['table_source_indices'])

    def test_withdrawn_medicine_has_no_png_and_omits_tables_and_conflicting_paragraphs(self):
        from tests.test_bdpm_rcp_sections import PNG
        with pymupdf.open() as pdf:
            p=pdf.new_page();p.insert_text((40,40),'RÉSUMÉ DES CARACTÉRISTIQUES DU PRODUIT')
            p.insert_text((40,70),'4.2 Posologie et mode d’administration')
            p.insert_text((40,110),'Paragraphe clair : dose 10 mg.')
            for x in (40,230,430):p.draw_line((x,160),(x,240))
            for y in (160,200,240):p.draw_line((40,y),(430,y))
            for x,y,t in [(50,180,'Population'),(240,180,'Dose'),(50,220,'Adultes'),(240,220,'20 mg')]:p.insert_text((x,y),t)
            p.insert_text((40,290),'Paragraphe en conflit avec une image.')
            p.insert_image(pymupdf.Rect(35,270,400,310),stream=PNG)
            p.insert_text((40,350),'Paragraphe clair apres la figure.')
            p.insert_text((40,400),"Ce médicament n'est plus autorisé")
            raw=pdf.tobytes()
        self.install(raw)
        with patch('drug_data_sync.bdpm.rcp_ema_sections._capture',side_effect=AssertionError('No capture for withdrawn PDF')):
            result=self.project()
        self.assertFalse(result.captures);self.assertFalse(result.image_sha256)
        text=self.text(result)
        self.assertIn('dose 10 mg',text);self.assertIn('clair apres',text)
        self.assertNotIn('Adultes',text);self.assertNotIn('20 mg',text)
        self.assertNotIn('Paragraphe en conflit',text)
        self.assertTrue(all(any(s.source=='ema_pdf' for s in d.status_assertions) for d in result.documents))
        self.assertTrue(any(d['code']=='withdrawn_ambiguous_content_excluded' and not d['blocking'] for d in result.diagnostics))

    def test_catalogue_withdrawal_alone_disables_capture(self):
        review=self.case.install_rcp()
        with closing(sqlite3.connect(self.case.fixture.path)) as db,db:
            db.execute("UPDATE bdpm_cis_raw SET authorization_status='Autorisation retirée'")
        with patch('drug_data_sync.bdpm.rcp_ema_sections._capture',side_effect=AssertionError('No capture')):
            result=self.project(review)
        self.assertFalse(result.captures)
        self.assertIn('Ne pas dépasser 10 mg',self.text(result))
        known=next(d for d in result.documents if d.cis=='60000001')
        self.assertTrue(any(s.value=='Autorisation retirée' for s in known.status_assertions))

    def test_underlined_prose_is_not_a_table_even_with_white_backgrounds(self):
        with pymupdf.open() as pdf:
            p=pdf.new_page()
            for y in (90,110,130,150,170,190):
                p.draw_rect(pymupdf.Rect(40,y,500,y+20),fill=(1,1,1),color=None)
            for y,t in [(100,'Contenu des gelules'),(120,'Amidon de mais'),(140,'Cellulose microcristalline'),
                        (180,'Enveloppe des gelules')]:
                p.insert_text((40,y),t)
                if y in (100,180):
                    width=pymupdf.get_text_length(t,fontsize=11)
                    p.draw_rect(pymupdf.Rect(40,y+1,40+width,y+1.5),fill=(0,0,0),color=None)
            lines=fixtures.AssemblyTests.graphic_lines(p)
            self.assertFalse(_table_drawings(p,lines))
            self.assertFalse(_ruled_table_boxes(p,lines,[]))

    def test_underlines_do_not_remove_real_table_borders(self):
        review=self.case.install_rcp()
        result=self.project(review)
        self.assertEqual(len(result.captures),2)
        self.assertNotIn('Affections A',self.text(result))

    def test_real_hyrimoz_notes_are_still_captured_by_expansion(self):
        source=Path('ingested_data/medis29/medis35-section-attachment-2026-11-27/run-12/hyrimoz/reference.pdf')
        if not source.exists():self.skipTest('Local PDF unavailable')
        with pymupdf.open(source) as original,pymupdf.open() as pdf:
            p=pdf.new_page();p.insert_text((40,40),'RÉSUMÉ DES CARACTÉRISTIQUES DU PRODUIT')
            p.insert_text((40,80),'5.1 Propriétés pharmacodynamiques')
            pdf.insert_pdf(original,from_page=33,to_page=33);self.install(pdf.tobytes())
        result=self.project()
        self.assertTrue(any(c['page']==2 and c['bbox'][1]<170 and c['bbox'][3]>=493
                            for c in result.captures))
        self.assertTrue(any(d['code']=='table_capture_expanded' for d in result.diagnostics))

    def test_real_opfolda_underlines_do_not_create_table(self):
        source=Path('ingested_data/medis29/medis35-section-attachment-2026-11-27/run-20/opfolda/reference.pdf')
        if not source.exists():self.skipTest('Local PDF unavailable')
        with pymupdf.open(source) as original,pymupdf.open() as pdf:
            pdf.insert_pdf(original,from_page=8,to_page=9)
            self.install(pdf.tobytes())
        result=self.project()
        self.assertFalse(result.captures)
        self.assertIn('Amidon',self.text(result))
        self.assertIn('Gélatine',self.text(result))

    def test_real_emtricitabine_table_is_attached_to_4_8_after_letter_cleaning(self):
        source=Path('ingested_data/medis29/medis35-section-attachment-2026-11-27/run-20/emtricitabine-tenofovir-disoproxil-krka/reference.pdf')
        if not source.exists():self.skipTest('Local PDF unavailable')
        with pymupdf.open(source) as original,pymupdf.open() as pdf:
            p=pdf.new_page();p.insert_text((40,40),'RÉSUMÉ DES CARACTÉRISTIQUES DU PRODUIT')
            p.insert_text((40,80),'4.7 Effets sur l’aptitude à conduire des véhicules et à utiliser des machines')
            pdf.insert_pdf(original,from_page=24,to_page=24);self.install(pdf.tobytes())
        result=self.project()
        section=next(s for s in result.documents[0].sections if s.number=='4.8')
        self.assertTrue(any(isinstance(c,TableImage) for c in section.content))
        source=result.manifest['qualification']['source_lines']
        cleaned=[d for d in result.diagnostics if d['code']=='native_text_cleaned' and d['text'].strip()=='I']
        self.assertEqual(len(cleaned),2)
        table_paths = {c['image_path'] for c in result.captures if 'table_bbox' in c}
        self.assertFalse(any(isinstance(c, TableImage) and c.image_path in table_paths
                             for s in result.documents[0].sections if s.number == '4.7' for c in s.content))
