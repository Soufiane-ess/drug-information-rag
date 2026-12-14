"""Direct JSON regressions; fixtures are small source-shaped HTML, offline."""
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from drug_data_sync.bdpm.rcp_html_render import Capture,CaptureBatch
from drug_data_sync.bdpm.rcp_sections import (Anomaly,Document,Heading,MedicineStatus,REQUIRED,SIGNALS,
    TableImage,Text,adverse_text,extract_sections,structure_issues)
from drug_data_sync.bdpm.rcp_section_workflow import SectionStore,atomic_write,image_issues,json_bytes
from bs4 import BeautifulSoup

from io import BytesIO
from PIL import Image
_buffer=BytesIO()
Image.new('RGB',(2,2),'white').save(_buffer,format='PNG')
PNG=_buffer.getvalue()



def html(changes=None):
    changes=changes or {}
    body='<p class="DateNotif">ANSM - Mis à jour le : 17/11/2026</p>'
    for number in REQUIRED:
        level = len(number.split("."))
        body+=f'<p class="AmmAnnexeTitre{level}">{number}. {SIGNALS[number]}</p>'+changes.get(number,f'<p>Texte {number}.</p>')
    return ('<main id="content" role="main"><div id="tabpanel-rcp-panel">'+body+'</div><div id="tabpanel-notice-panel"><p>Notice exclue</p></div></main>').encode()


def effects():
    return '<table><tr><th>Catégorie</th><th>Effet indésirable</th><th>Fréquence</th></tr><tr><td rowspan="2">Affections digestives</td><td>Diarrhée</td><td>Très fréquent</td></tr><tr><td>Nausées, vomissements (si association)</td><td>Fréquent</td></tr></table>'


class SectionsTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup);self.root=Path(self.temp.name)

    def extract(self,raw):
        def capture(raw,locators,**kwargs):return CaptureBatch(tuple(Capture(PNG,1,1,'fake',()) for _ in locators),1,1,1)
        with patch('drug_data_sync.bdpm.rcp_sections.capture_tables',side_effect=capture):
            return extract_sections(raw,cis='60000001',source_url='https://base-donnees-publique.medicaments.gouv.fr/medicament/60000001/extrait',
                raw_path='sqlite:///fixture.sqlite#sha256='+hashlib.sha256(raw).hexdigest(),image_root=self.root/'images')

    def test_direct_contract_and_no_content_loss(self):
        result=self.extract(html({'4.5':'<p class="AmmAnnexeTitre3">Induction du CYP1A2</p><p>Ne <b>pas</b> dépasser 10 <span>mg</span>.</p><ul><li>Si adulte<ul><li>Précaution</li></ul></li><li>Si enfant</li></ul>'}))
        self.assertTrue(result.passed,result.anomalies)
        document=json.loads(result.document.model_dump_json())
        self.assertNotIn('units',document)
        self.assertEqual(result.metrics['uncovered_text_nodes'],0)
        section=next(s for s in result.document.sections if s.number=='4.5')
        self.assertEqual([i.type for i in section.content],['heading','text','text','text','text'])
        self.assertEqual(section.content[1].text,'Ne pas dépasser 10 mg.')
        self.assertNotIn('Notice exclue',result.document.model_dump_json())

    def test_all_42_tables_images_nested_and_order(self):
        raw=html({'4.2':'<p>Avant</p><table><tr><td>Externe<table><tr><td>Interne</td></tr></table></td></tr></table><p>Après</p>'})
        original=raw[:];result=self.extract(raw);section=next(s for s in result.document.sections if s.number=='4.2')
        self.assertTrue(result.passed,result.anomalies);self.assertEqual(raw,original)
        self.assertEqual([i.type for i in section.content],['text','table_image','table_image','text'])
        self.assertEqual(result.metrics['tables'],2)
        self.assertEqual(image_issues(result.document,result.image_sha256,manual=False)[0],[])

    def test_grouped_48_and_notes_fallback_nonblocking_with_png(self):
        result=self.extract(html({'4.8':effects()}));section=next(s for s in result.document.sections if s.number=='4.8')
        self.assertTrue(result.passed,result.anomalies);self.assertEqual(len(section.content),1)
        self.assertIn('Diarrhée\nFréquence : Très fréquent',section.content[0].text)
        self.assertIn('Nausées, vomissements (si association)\nFréquence : Fréquent',section.content[0].text)
        fallback=self.extract(html({'4.8':effects().replace('Diarrhée','Diarrhée<sup>1</sup>')}))
        self.assertTrue(fallback.passed,fallback.anomalies)
        self.assertTrue(any(i.code=='adverse_fallback' and not i.blocking for i in fallback.anomalies))
        self.assertTrue(any(isinstance(i,TableImage) for s in fallback.document.sections for i in s.content))

    def test_section_order_missing_and_unsafe_boundaries(self):
        raw=html().replace(b'4.5. interactions',b'4.8. effetsindesirables')
        result=self.extract(raw)
        self.assertFalse(result.passed);self.assertIn('missing_section',[i.code for i in result.anomalies])
        self.assertIn('duplicate_section',[i.code for i in result.anomalies])
        unsafe=self.extract(b'<div id="tabpanel-rcp-panel"><p>1. denomination</p></div>')
        self.assertFalse(unsafe.passed)

    def test_image_failure_no_silent_loss(self):
        with patch('drug_data_sync.bdpm.rcp_sections.capture_tables',side_effect=RuntimeError('browser unavailable')):
            result=extract_sections(html({'4.2':'<table><tr><td>10 mg</td></tr></table>'}),cis='60000001',source_url='local',raw_path='sqlite:///x#sha256=x',image_root=self.root)
        self.assertFalse(result.passed);self.assertIn('capture_failed',[i.code for i in result.anomalies])
        self.assertIsNone(next(i for s in result.document.sections for i in s.content if isinstance(i,TableImage)).image_path)

    def test_nonparagraph_cell_text_never_disappears(self):
        source=effects().replace('<td>Diarrhée</td>','<td>ATTENTION<p>Diarrhée</p></td>')
        table=BeautifulSoup(source,'html5lib').find('table')
        with self.assertRaisesRegex(ValueError,'non représenté'):adverse_text(table)

    def test_typography_and_numeric_paragraph_are_not_rewritten_as_sections(self):
        result=self.extract(html({'4.2':'<p>Surface : 1 cm<sup>2</sup>. Débit : 10<sup>9</sup>/L. Note<sup>a</sup>. H<sub>2</sub>O.</p><p>10 mg par jour.</p>'}))
        section=next(s for s in result.document.sections if s.number=='4.2')
        self.assertEqual(section.content[0].text,'Surface : 1 cm². Débit : 10⁹/L. Note^{a}. H₂O.')
        self.assertIsInstance(section.content[1],Text)

    def test_preamble_and_nested_numbered_titles_keep_their_context(self):
        raw = html({'6.6': '<div class="AmmAnnexeTitre3"><p>1. Reconstitution</p></div><p>Texte interne.</p>'})
        raw = raw.replace(b'<p class="DateNotif">', b'<p>Avertissement initial.</p><p class="DateNotif">')
        result = self.extract(raw)
        self.assertTrue(result.passed, result.anomalies)
        preamble = result.document.sections[0]
        self.assertEqual((preamble.number, preamble.title), (None, 'Préambule'))
        self.assertEqual(preamble.content[0].text, 'Avertissement initial.')
        section = next(s for s in result.document.sections if s.number == '6.6')
        self.assertEqual([item.text for item in section.content], ['1. Reconstitution', 'Texte interne.'])

    def test_body_paragraph_with_matching_toc_heading_opens_regulatory_section(self):
        body = ('<p class="AmmCorpsTexte"><a name="_Toc123"></a><a name="_Toc456">'
                '<b>6.1. Liste des excipient</b></a><b>s</b></p>')
        raw = html({'6.1': '<p>Contenu de la rubrique.</p>'}).replace(
            b'<p class="AmmAnnexeTitre2">6.1. listedesexcipients</p>', body.encode())
        result = self.extract(raw)
        self.assertTrue(result.passed, result.anomalies)
        section = next(s for s in result.document.sections if s.number == '6.1')
        self.assertEqual(section.title, 'Liste des excipients')
        self.assertEqual(section.content, [Text(text='Contenu de la rubrique.')])

    def test_body_heading_fallback_requires_matching_title_and_toc_anchor(self):
        for paragraph in (
            '<p class="AmmCorpsTexte">6.1. Liste des excipients</p>',
            '<p class="AmmCorpsTexte"><a name="_Toc123"></a>6.1. Liste des excipients</p>',
            '<p class="AmmCorpsTexte"><a name="_Toc123">6.1. Étape de reconstitution</a></p>',
            '<div class="AmmAnnexeTitre3"><p class="AmmCorpsTexte"><a name="_Toc123">'
            '6.1. Liste des excipients</a></p></div>',
        ):
            with self.subTest(paragraph=paragraph):
                result = self.extract(html({'6.1': paragraph}))
                self.assertEqual(sum(s.number == '6.1' for s in result.document.sections), 1)

    def test_source_images_are_ignored_and_adjacent_text_is_retained(self):
        result = self.extract(html({'4.2': '<div>Avant <img src="missing.png" alt="Illustration">Après</div>'
                                       '<p><svg><text>Dessin</text></svg></p>'}))
        self.assertTrue(result.passed, result.anomalies)
        section = next(s for s in result.document.sections if s.number == '4.2')
        self.assertEqual([block.text for block in section.content if isinstance(block, Text)], ['Avant Après'])


class PublicationTests(unittest.TestCase):
    setUp=SectionsTests.setUp
    extract=SectionsTests.extract
    # Only reuse setUp/extract helpers, not inherited test cases.
    def test_manual_different_transcription_auto_validated_without_overwrite(self):
        baseline=self.extract(html());store=SectionStore(self.root/'extractions')
        first=store._publish(baseline,'0'*64,{'fixture':'read-only'})
        self.assertTrue(first['validated'])
        identifier=baseline.document.document_id;corrected=baseline.document.model_copy(deep=True)
        corrected.sections[0].content[0].text='Transcription corrigée avec 12 mg au lieu de 10 mg.'
        path=store.root/'corrected'/(identifier+'.json');atomic_write(path,json_bytes(corrected.model_dump(mode='json')))
        before=path.read_bytes();second=store._publish(baseline,'0'*64,{'fixture':'read-only'})
        self.assertTrue(second['validated']);self.assertEqual(path.read_bytes(),before)
        self.assertEqual(Document.model_validate_json((store.root/'validated'/(identifier+'.json')).read_bytes()),corrected)
        issues=json.loads((store.root/'anomalies'/identifier/'anomalies.json').read_text())['issues']
        self.assertTrue(any(i['code']=='manual_transcription' and not i['blocking'] for i in issues))
        self.assertTrue((store.root/'history'/identifier/(first['candidate_sha256']+'.json')).exists())

    def test_invalid_correction_revokes_and_keeps_history(self):
        source=self.extract(html());store=SectionStore(self.root/'extractions');first=store._publish(source,'0'*64,{})
        identifier=source.document.document_id
        path=store.root/'corrected'/(identifier+'.json');atomic_write(path,b'{invalid')
        result=store._publish(source,'0'*64,{})
        self.assertFalse(result['validated']);self.assertFalse((store.root/'validated'/(identifier+'.json')).exists())
        self.assertTrue((store.root/'history'/identifier/(first['candidate_sha256']+'.json')).exists())
        self.assertEqual(path.read_bytes(),b'{invalid')

    def test_wrong_source_status_or_deleted_table_rejected(self):
        source=self.extract(html({'4.2':'<table><tr><td>10 mg</td></tr></table>'}));store=SectionStore(self.root/'extractions')
        store._publish(source,'0'*64,{})
        for mutation in ['raw','table','sections']:
            c=source.document.model_copy(deep=True)
            if mutation=='raw':c.raw_path='sqlite:///another#sha256=unknown'
            elif mutation=='table':next(s for s in c.sections if s.number=='4.2').content=[]
            else:c.sections=c.sections[:-1]
            atomic_write(store.root/'corrected'/(c.document_id+'.json'),json_bytes(c.model_dump(mode='json')))
            self.assertFalse(store._publish(source,'0'*64,{})['validated'])

    def test_png_corruption_rejected_even_with_manual_file(self):
        source=self.extract(html({'4.2':'<table><tr><td>10 mg</td></tr></table>'}));store=SectionStore(self.root/'extractions');store._publish(source,'0'*64,{})
        atomic_write(store.root/'corrected'/(source.document.document_id+'.json'),json_bytes(source.document.model_dump(mode='json')))
        path=Path(next(i.image_path for s in source.document.sections for i in s.content if isinstance(i,TableImage)))
        path.write_bytes(PNG+b'altered')
        self.assertFalse(store._publish(source,'0'*64,{})['validated'])

    def test_missing_manual_input_never_silently_replaced_by_auto_extraction(self):
        source=self.extract(html());store=SectionStore(self.root/'extractions')
        identifier=source.document.document_id;corrected=store.root/'corrected'/(identifier+'.json')
        atomic_write(corrected,json_bytes(source.document.model_dump(mode='json')))
        first=store._publish(source,'0'*64,{})
        self.assertTrue(first['validated']);corrected.unlink()
        self.assertFalse(store._publish(source,'0'*64,{})['validated'])
        self.assertFalse(store._publish(source,'0'*64,{})['validated'])
        self.assertTrue((store.root/'history'/identifier/(first['candidate_sha256']+'.json')).exists())


    def test_adverse_png_fallback_published_but_unverified_transcription_blocked(self):
        source=self.extract(html({'4.8':effects().replace('Diarrhée','Diarrhée<sup>1</sup>')}))
        store=SectionStore(self.root/'extractions');store._publish(source,'0'*64,{})
        corrected=store.root/'corrected'/(source.document.document_id+'.json')
        atomic_write(corrected,json_bytes(source.document.model_dump(mode='json')))
        result=store._publish(source,'0'*64,{})
        self.assertTrue(result['validated'])
        issues=json.loads(Path(result['anomalies_path']).read_text())['issues']
        self.assertTrue(any(i['code']=='adverse_fallback' and not i['blocking'] for i in issues))
        # Changed text is not evidence that the source ambiguity is resolved.
        document=source.document.model_copy(deep=True)
        next(s for s in document.sections if s.number=='4.8').content=[Text(text='Transcription manuelle des effets, fréquences et note 1.')]
        atomic_write(corrected,json_bytes(document.model_dump(mode='json')))
        self.assertFalse(store._publish(source,'0'*64,{})['validated'])

    def test_adverse_fallback_without_usable_png_stays_blocked(self):
        raw=html({'4.8':effects().replace('Diarrhée','Diarrhée<sup>1</sup>')})
        with patch('drug_data_sync.bdpm.rcp_sections.capture_tables',side_effect=RuntimeError('capture impossible')):
            source=extract_sections(raw,cis='60000001',source_url='local',raw_path='sqlite:///x#sha256=x',image_root=self.root)
        store=SectionStore(self.root/'extractions');result=store._publish(source,'0'*64,{})
        self.assertFalse(result['validated'])
        issues=json.loads(Path(result['anomalies_path']).read_text())['issues']
        self.assertTrue(any(i['code']=='adverse_fallback' and not i['blocking'] for i in issues))
        self.assertTrue(any(i['code']=='capture_failed' and i['blocking'] for i in issues))
        self.assertTrue(any(i['code']=='image_integrity' and i['blocking'] for i in issues))

    def test_adverse_fallback_png_corruption_revokes_publication(self):
        source=self.extract(html({'4.8':effects().replace('Diarrhée','Diarrhée<sup>1</sup>')}))
        store=SectionStore(self.root/'extractions');self.assertTrue(store._publish(source,'0'*64,{})['validated'])
        image=next(i for s in source.document.sections for i in s.content if isinstance(i,TableImage))
        Path(image.image_path).write_bytes(PNG+b'corrupt')
        result=store._publish(source,'0'*64,{})
        self.assertFalse(result['validated'])
        self.assertTrue(any(i['code']=='image_integrity' and i['blocking'] for i in json.loads(Path(result['anomalies_path']).read_text())['issues']))

    def test_changed_text_never_proves_resolution_of_source_ambiguity(self):
        cases=[('4.8',effects().replace('Diarrhée','Diarrhée<sup>1</sup>'),'adverse_fallback'),
               ('4.2','<p>Avant<math><mi>x</mi></math>Après</p>','nontext_content')]
        for number,content,code in cases:
            source=self.extract(html({number:content}))
            store=SectionStore(self.root/code)
            for replacement in (Text(text=' '),Text(text='Texte quelconque.'),Heading(text='Transcription validée.')):
                with self.subTest(code=code,replacement=replacement):
                    document=source.document.model_copy(deep=True)
                    next(s for s in document.sections if s.number==number).content=[replacement]
                    path=store.root/'corrected'/(document.document_id+'.json')
                    atomic_write(path,json_bytes(document.model_dump(mode='json')))
                    self.assertFalse(store._publish(source,'0'*64,{})['validated'])
                    report=json.loads((store.root/'anomalies'/document.document_id/'anomalies.json').read_text())
                    self.assertTrue(any(i['code']==code and i['blocking'] and i['section']==number
                                        and i['content_index']==0 for i in report['issues']))
                    self.assertFalse((store.root/'validated'/(document.document_id+'.json')).exists())

    def test_unknown_source_blocker_is_preserved_even_with_valid_json(self):
        source=self.extract(html())
        source.anomalies.append(Anomaly('unverifiable_source_problem','Preuve source indisponible','4.3',0))
        store=SectionStore(self.root/'extractions')
        document=source.document.model_copy(deep=True)
        document.sections[0].content[0].text='Correction ailleurs.'
        atomic_write(store.root/'corrected'/(document.document_id+'.json'),json_bytes(document.model_dump(mode='json')))
        result=store._publish(source,'0'*64,{})
        self.assertFalse(result['validated'])
        report=json.loads(Path(result['anomalies_path']).read_text())
        self.assertIn(asdict(source.anomalies[0]),report['issues'])

    def test_manual_png_does_not_prove_failed_capture_is_complete(self):
        with patch('drug_data_sync.bdpm.rcp_sections.capture_tables',side_effect=RuntimeError('capture impossible')):
            source=extract_sections(html({'4.2':'<table><tr><td>10 mg</td></tr></table>'}),
                cis='60000001',source_url='local',raw_path='sqlite:///x#sha256=x',image_root=self.root)
        document=source.document.model_copy(deep=True)
        manual=self.root/'manual.png';manual.write_bytes(PNG)
        next(s for s in document.sections if s.number=='4.2').content[0].image_path=str(manual)
        store=SectionStore(self.root/'extractions')
        atomic_write(store.root/'corrected'/(document.document_id+'.json'),json_bytes(document.model_dump(mode='json')))
        result=store._publish(source,'0'*64,{})
        self.assertFalse(result['validated'])
        report=json.loads(Path(result['anomalies_path']).read_text())
        self.assertTrue(any(i['code']=='capture_failed' and i['blocking'] for i in report['issues']))
        self.assertFalse(any(i['code']=='image_integrity' for i in report['issues']))

    def test_verifiable_empty_text_resolution_is_published_automatically(self):
        source=self.extract(html())
        source.document.sections[0].content[0].text=''
        source.anomalies=structure_issues(source.document)
        store=SectionStore(self.root/'extractions')
        self.assertFalse(store._publish(source,'0'*64,{})['validated'])
        document=source.document.model_copy(deep=True)
        document.sections[0].content[0].text='Transcription différente autorisée.'
        corrected=store.root/'corrected'/(document.document_id+'.json')
        atomic_write(corrected,json_bytes(document.model_dump(mode='json')))
        before=corrected.read_bytes();result=store._publish(source,'0'*64,{})
        self.assertTrue(result['validated'])
        self.assertEqual(corrected.read_bytes(),before)
        self.assertEqual(Document.model_validate_json((store.root/'validated'/(document.document_id+'.json')).read_bytes()),document)
        self.assertFalse(any(i['blocking'] for i in json.loads(Path(result['anomalies_path']).read_text())['issues']))

    def test_successful_recapture_clears_technical_blocker_automatically(self):
        raw=html({'4.2':'<table><tr><td>10 mg</td></tr></table>'})
        with patch('drug_data_sync.bdpm.rcp_sections.capture_tables',side_effect=RuntimeError('capture impossible')):
            failed=extract_sections(raw,cis='60000001',source_url='local',raw_path='sqlite:///x#sha256=x',image_root=self.root)
        store=SectionStore(self.root/'extractions')
        self.assertFalse(store._publish(failed,'0'*64,{})['validated'])
        successful=self.extract(raw)
        result=store._publish(successful,'0'*64,{})
        self.assertTrue(result['validated'])
        self.assertFalse(any(i['blocking'] for i in json.loads(Path(result['anomalies_path']).read_text())['issues']))

    def test_invalid_json_preserves_initial_source_anomalies(self):
        source=self.extract(html({'4.2':'<p>Avant<math><mi>x</mi></math>Après</p>'}))
        store=SectionStore(self.root/'extractions')
        atomic_write(store.root/'corrected'/(source.document.document_id+'.json'),b'{invalid')
        result=store._publish(source,'0'*64,{})
        self.assertFalse(result['validated'])
        issues=json.loads(Path(result['anomalies_path']).read_text())['issues']
        self.assertTrue(any(i['code']=='correction_invalid' for i in issues))
        self.assertTrue(any(i['code']=='nontext_content' and i['blocking'] for i in issues))

    def test_unnumbered_source_section_cannot_be_deleted(self):
        raw=html().replace(b'<p class="DateNotif">',b'<p>Preambule source.</p><p class="DateNotif">')
        source=self.extract(raw);self.assertIsNone(source.document.sections[0].number)
        document=source.document.model_copy(deep=True);document.sections=document.sections[1:]
        store=SectionStore(self.root/'extractions')
        atomic_write(store.root/'corrected'/(document.document_id+'.json'),json_bytes(document.model_dump(mode='json')))
        result=store._publish(source,'0'*64,{})
        self.assertFalse(result['validated'])
        issues=json.loads(Path(result['anomalies_path']).read_text())['issues']
        self.assertTrue(any(i['code']=='source_section_missing' and i['section'] is None for i in issues))

    def test_all_source_sections_including_optional_must_survive_correction(self):
        raw=html()
        for parent in ('4','5','6'):
            raw=raw.replace(f'<p class="AmmAnnexeTitre2">{parent}.1.'.encode(),
                f'<p class="AmmAnnexeTitre1">{parent}. {SIGNALS[parent]}</p><p class="AmmAnnexeTitre2">{parent}.1.'.encode())
        raw=raw.replace(b'</div><div id="tabpanel-notice-panel">',
            b'<p class="AmmAnnexeTitre1">11. Dosimetrie</p><p>Texte 11.</p><p class="AmmAnnexeTitre1">12. Instructions</p><p>Texte 12.</p></div><div id="tabpanel-notice-panel">')
        source=self.extract(raw);self.assertTrue(source.passed,source.anomalies)
        store=SectionStore(self.root/'extractions');first=store._publish(source,'0'*64,{})
        for number in ('4','5','6','11','12'):
            with self.subTest(number=number):
                document=source.document.model_copy(deep=True)
                document.sections=[s for s in document.sections if s.number!=number]
                atomic_write(store.root/'corrected'/(document.document_id+'.json'),json_bytes(document.model_dump(mode='json')))
                result=store._publish(source,'0'*64,{})
                self.assertFalse(result['validated'])
                issues=json.loads(Path(result['anomalies_path']).read_text())['issues']
                self.assertTrue(any(i['code']=='source_section_missing' and i['section']==number for i in issues))
                self.assertFalse((store.root/'validated'/(document.document_id+'.json')).exists())
        self.assertTrue((store.root/'history'/source.document.document_id/(first['candidate_sha256']+'.json')).exists())

    def test_section_identifiers_and_source_order_are_checked(self):
        from drug_data_sync.bdpm.rcp_section_workflow import correction_issues
        raw=html().replace(b'</div><div id="tabpanel-notice-panel">',
            b'<p class="AmmAnnexeTitre1">11. Dosimetrie</p><p>Texte 11.</p></div><div id="tabpanel-notice-panel">')
        source=self.extract(raw)
        changed=source.document.model_copy(deep=True);changed.sections[-1].number='12'
        self.assertIn('section_identifier_changed',[i.code for i in correction_issues(changed,source.document)])
        changed=source.document.model_copy(deep=True);changed.sections[0],changed.sections[1]=changed.sections[1],changed.sections[0]
        self.assertIn('source_section_order',[i.code for i in correction_issues(changed,source.document)])
        changed=source.document.model_copy(deep=True);changed.sections[-1].content[0].text='Contenu médical corrigé.'
        self.assertFalse(any(i.blocking for i in correction_issues(changed,source.document)))

    def test_unchanged_draft_does_not_clear_nontext_omission(self):
        source=self.extract(html({'4.2':'<p>Avant<math><mi>x</mi></math>Après</p>'}));store=SectionStore(self.root/'extractions')
        atomic_write(store.root/'corrected'/(source.document.document_id+'.json'),json_bytes(source.document.model_dump(mode='json')))
        self.assertFalse(store._publish(source,'0'*64,{})['validated'])

    def test_reordered_image_rejected(self):
        from drug_data_sync.bdpm.rcp_section_workflow import correction_issues
        source=self.extract(html({'4.2':'<table><tr><td>A</td></tr></table><table><tr><td>B</td></tr></table>'}))
        # Distinct paths represent two distinct source tables, not identical-byte deduplication.
        document=source.document.model_copy(deep=True);section=next(s for s in document.sections if s.number=='4.2')
        section.content[0].image_path='first.png';section.content[1].image_path='second.png'
        changed=document.model_copy(deep=True);changed_section=next(s for s in changed.sections if s.number=='4.2')
        changed_section.content.reverse()
        self.assertIn('image_order_changed',[i.code for i in correction_issues(changed,document)])

    def test_first_time_manual_png_is_decoded_not_just_header_checked(self):
        source=self.extract(html({'4.2':'<table><tr><td>10 mg</td></tr></table>'}))
        document=source.document.model_copy(deep=True);section=next(s for s in document.sections if s.number=='4.2')
        path=self.root/'truncated.png';path.write_bytes(PNG[:24]);section.content[0].image_path=str(path)
        self.assertTrue(image_issues(document,{},manual=True)[0])



class WorkflowTests(unittest.TestCase):
    setUp=SectionsTests.setUp
    extract=SectionsTests.extract

    def test_catalog_workflow_revalidation_uri_and_withdrawn_status(self):
        import sqlite3
        import io
        from contextlib import redirect_stdout
        from drug_data_sync.bdpm.rcp_catalog import RcpDocumentCatalog
        from drug_data_sync.bdpm.rcp_section_workflow import main,digest
        raw=html();sha=hashlib.sha256(raw).hexdigest();db=self.root/'catalog with spaces.sqlite'
        with sqlite3.connect(db) as connection:
            connection.executescript('CREATE TABLE bdpm_rcp_document_raw(sha256 TEXT,content BLOB);'
                'CREATE TABLE bdpm_rcp_acquisition(id INTEGER,snapshot_id TEXT,source_url TEXT,sha256 TEXT);'
                'CREATE TABLE bdpm_rcp_association(acquisition_id INTEGER,cis TEXT,source TEXT,document_type TEXT);'
                'CREATE TABLE bdpm_cis_raw(snapshot_id TEXT,cis TEXT,authorization_status TEXT,commercialization_status TEXT,availability_status TEXT);')
            connection.execute('INSERT INTO bdpm_rcp_document_raw VALUES (?,?)',(sha,raw))
            connection.execute('INSERT INTO bdpm_rcp_acquisition VALUES (1,?,?,?)',('fixture','https://base-donnees-publique.medicaments.gouv.fr/medicament/60000001/extrait',sha))
            for cis,status in [('60000001','Retiré'),('60000002','Commercialisé')]:
                connection.execute('INSERT INTO bdpm_rcp_association VALUES (1,?,?,?)',(cis,'BDPM','HTML'))
                connection.execute('INSERT INTO bdpm_cis_raw VALUES (?,?,?,?,?)',('fixture',cis,'Autorisé',status,'Disponible'))
        before=digest(db);store=SectionStore(self.root/'output');result=store.process(RcpDocumentCatalog(db),sha,'60000001')
        self.assertTrue(result['validated']);identifier=result['document_id']
        file=store.root/'validated'/(identifier+'.json');document=Document.model_validate_json(file.read_bytes())
        self.assertIn('%20',document.raw_path);self.assertTrue(document.raw_path.endswith('#sha256='+sha))
        self.assertTrue(any(s.cis=='60000001' and s.value=='Retiré' for s in document.status_assertions))
        self.assertEqual(len(document.status_assertions),6)
        corrected=store.root/'corrected'/(identifier+'.json');document.sections[0].content[0].text='Transcription différente fournie manuellement.'
        atomic_write(corrected,json_bytes(document.model_dump(mode='json')));correction_before=corrected.read_bytes()
        stdout=io.StringIO()
        with patch('sys.argv',['medis28','--output',str(store.root),'revalidate','--all']),redirect_stdout(stdout):main()
        self.assertTrue(json.loads(stdout.getvalue())[0]['validated'])
        self.assertEqual(corrected.read_bytes(),correction_before);self.assertEqual(digest(db),before)
        self.assertEqual(RcpDocumentCatalog(db).read(sha),raw)



if __name__=='__main__':unittest.main()
