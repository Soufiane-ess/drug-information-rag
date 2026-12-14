"""MEDIS-31 CIS identities, full PDF retention and Notice context."""
from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import pymupdf

from drug_data_sync.bdpm import rcp_ema_sections
from drug_data_sync.bdpm.rcp_ema_qualification import EmaDocument, SourceLine, segment, catalogue_documents
from drug_data_sync.bdpm.rcp_ema_sections import project_ema_pdf, ema_structure_issues
from drug_data_sync.bdpm.rcp_ema_workflow import EmaSectionStore, load_draft
from drug_data_sync.bdpm.rcp_section_workflow import atomic_write, correction_issues, json_bytes, digest
from drug_data_sync.bdpm.rcp_sections import REQUIRED, Section, Text, Heading
from tests import test_ema_pdf


class CisContentTests(unittest.TestCase):
    def setUp(self):
        self.fixture=test_ema_pdf.CatalogueSourceTests();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        with closing(sqlite3.connect(self.fixture.path)) as db,db:
            db.execute('INSERT INTO bdpm_cis_raw VALUES (?,?,?,?,?)',('60000002','s',None,None,None))

    def install(self, texts):
        with pymupdf.open() as pdf:
            for content in texts:
                page=pdf.new_page(width=700,height=900)
                for i,text in enumerate(content):page.insert_text((40,45+i*24),text,fontsize=10)
                page.insert_text((350,880),str(len(pdf)),fontsize=9)
            raw=pdf.tobytes()
        sha=hashlib.sha256(raw).hexdigest()
        with closing(sqlite3.connect(self.fixture.path)) as db,db:
            db.execute('UPDATE bdpm_rcp_document_raw SET sha256=?,content=?',(sha,raw))
            db.execute('UPDATE bdpm_rcp_acquisition SET sha256=?',(sha,))
        return sha

    def test_pdf_projected_once_and_shared_without_inventing_cis_scope(self):
        sha=self.install([
            ['Préface conservée','RÉSUMÉ DES CARACTÉRISTIQUES DU PRODUIT','1. Dénomination du médicament',
             'Produit A','2. Composition qualitative et quantitative','10 mg si absence de fièvre.',
             'Résumé des Caractéristiques du Produit / notice du médicament à radiomarquer.'],
            ['ANNEXE III','B. NOTICE','1. Qu’est-ce que ce médicament ?',
             'Texte destiné au patient.','4. Quels sont les effets indésirables ?', 'Ne pas utiliser si allergie.'],
            ['ANNEXE II','Autre annexe conservée.']])
        before=self.fixture.path.read_bytes()
        with patch.object(rcp_ema_sections,'_assemble',wraps=rcp_ema_sections._assemble) as assemble:
            result=project_ema_pdf(self.fixture.path,sha,self.root/'images')
        self.assertEqual(assemble.call_count,1)
        self.assertEqual([d.document_id for d in result.documents],['EMA-RCP-60000001','EMA-RCP-60000002'])
        first,second=result.documents
        self.assertEqual(first.sections,second.sections)
        self.assertIsNot(first.sections[0],second.sections[0])
        self.assertEqual(first.cis_associations,['60000001','60000002'])
        self.assertTrue(all(s.cis==first.cis for s in first.status_assertions))
        self.assertTrue(any(s.value=='Retirée' for s in first.status_assertions))
        self.assertTrue(all(s.cis==second.cis for s in second.status_assertions))
        notice=next(s for s in first.sections if s.title=='Notice')
        self.assertIsNone(notice.number)
        self.assertTrue(any(isinstance(c,Heading) and c.text.startswith('4.') for c in notice.content))
        self.assertTrue(any('Ne pas utiliser si allergie' in c.text for c in notice.content if isinstance(c,(Text,Heading))))
        all_text=' '.join(c.text for s in first.sections for c in s.content if isinstance(c,(Text,Heading)))
        for expected in ('Préface conservée','Autre annexe conservée','10 mg si absence','radiomarquer'):
            self.assertIn(expected,all_text)
        self.assertFalse(any(i.code=='unassigned_content' for i in ema_structure_issues(first)))
        self.assertEqual(len([d for d in result.diagnostics if d['code']=='page_number_excluded']),3)
        self.assertEqual(self.fixture.path.read_bytes(),before)
        self.assertNotIn('units',result.manifest['qualification'])

    def test_internal_references_and_section_one_never_create_identities(self):
        texts=['RÉSUMÉ DES CARACTÉRISTIQUES DU PRODUIT',
            'Résumé des Caractéristiques du Produit / notice du médicament à radiomarquer.',
            'Résumé des Caractéristiques du Produit des médicaments contenant de la lamivudine et indiqués dans',
            'résumé des caractéristiques du produit, soit de respecter une fenêtre thérapeutique d’au moins',
            '1. Dénomination du médicament','Produit A','2. Composition qualitative et quantitative',
            '3. Forme pharmaceutique','1. Dénomination du médicament','Produit B']
        spans=segment([SourceLine(1,i,t) for i,t in enumerate(texts)],'a'*64)
        self.assertEqual(len(spans),1)
        self.assertFalse(hasattr(spans[0],'unit_id'))
        self.assertEqual((spans[0].start,spans[0].end),(0,len(texts)))

    def test_notice_only_and_non_rcp_content_remain_in_json(self):
        for i,lines in enumerate((['NOTICE','1. Information du patient','Texte patient conservé'],
                                  ['Numéro AMM UE','Présentation sans contenu clinique RCP'])):
            with self.subTest(lines=lines):
                sha=self.install([lines])
                result=project_ema_pdf(self.fixture.path,sha,self.root/f'images-{i}')
                self.assertEqual(len(result.documents),2)
                self.assertTrue(all(s.number is None for d in result.documents for s in d.sections))
                self.assertEqual(result.documents[0].sections[0].title,'Notice' if not i else 'Contenu non qualifié')
                self.assertTrue(
                    any(
                        issue['code'] == 'qualification_review_required'
                        and not issue['blocking']
                        for issue in result.diagnostics
                    )
                )
                self.assertFalse(any(issue['blocking'] for issue in result.diagnostics))

    def test_cis_identity_must_match_catalogue_association(self):
        base=dict(document_id='EMA-RCP-60000001',cis='60000001',source_url='local',raw_path='local',cis_associations=['60000001'])
        EmaDocument(**base)
        for bad in ({'document_id':'EMA-RCP-60000002'},{'cis_associations':['60000002']},
                    {'document_id':'EMA-'+'a'*64+'-U0001'}):
            with self.assertRaises(ValueError):EmaDocument(**(base|bad))
        with self.assertRaisesRegex(ValueError,'matching acquisition'):
            catalogue_documents(dict(associations=[dict(cis='60000001',acquisition_id=2)],acquisitions=[dict(id=1,source_url='wrong')]))

    def test_clinical_sequences_and_notice_have_distinct_validation(self):
        doc=EmaDocument(document_id='EMA-RCP-60000001',cis='60000001',source_url='local',raw_path='local',cis_associations=['60000001'],
            sections=[Section(number=n,title=n,content=[Text(text='Source')]) for n in REQUIRED])
        doc.sections += [Section(number=None,title='Notice',content=[Heading(text='4. Effets'),Text(text='Texte patient')])]
        self.assertEqual(ema_structure_issues(doc),[])
        corrected=doc.model_copy(deep=True);corrected.sections[-1].content[1].text='Transcription différente'
        self.assertFalse(any(i.blocking for i in correction_issues(corrected,doc,structure_check=ema_structure_issues)))
        corrected.sections.pop()
        self.assertTrue(any(i.code=='source_section_missing' for i in correction_issues(corrected,doc,structure_check=ema_structure_issues)))
        second=[s.model_copy(deep=True) for s in doc.sections if s.number is not None]
        doc.sections[-1:-1]=second
        self.assertEqual(ema_structure_issues(doc),[])
        doc.sections[1].number='1'
        self.assertTrue(any(i.code=='missing_section' for i in ema_structure_issues(doc)))

    def test_other_raw_cannot_revoke_current_cis_publication(self):
        store=EmaSectionStore(self.root/'store')
        identifier='EMA-RCP-60000001';sha='a'*64
        doc=EmaDocument(document_id=identifier,cis='60000001',source_url='local',
            raw_path='sqlite:///catalog#sha256='+sha,cis_associations=['60000001'])
        current=store.root/'technically_validated'/(identifier+'.json')
        atomic_write(current,json_bytes(doc.model_dump()))
        store._revoke([identifier],raw_sha='b'*64)
        self.assertTrue(current.exists())
        store._revoke([identifier],raw_sha=sha)
        self.assertFalse(current.exists())
        self.assertTrue(list((store.root/'history'/identifier).glob('*.json')))
