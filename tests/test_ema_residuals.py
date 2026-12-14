"""Generic rules for the residual EMA sample; names only locate regression evidence."""
import unittest
from contextlib import closing
from pathlib import Path

import pymupdf

from drug_data_sync.bdpm.rcp_ema_qualification import SourceLine, native_cleaning, document_status, status_assertions
from drug_data_sync.bdpm.rcp_ema_sections import _formula_boxes, _automatic_figure_text, _warning_boxes, _column_table_boxes
from tests import test_ema_sections as fixtures


class ResidualTests(unittest.TestCase):
    def test_cleanup_preserves_adjacent_heading_and_valid_sequence(self):
        lines=[SourceLine(1,0,'dLdLdLdLdLdLmLdLdLdLdLdLmL1.'),SourceLine(1,1,'DÉNOMINATION DU MÉDICAMENT'),
               SourceLine(1,2,'10 mg'),SourceLine(1,3,'AAAAAAAAAAAAAAAA'),SourceLine(1,4,'ADN et ARN')]
        self.assertEqual(native_cleaning(lines),{0:('1.','repetitive_nonlexical_sequence')})
        self.assertTrue(lines[0].text.startswith('dL'))

    def test_isolated_letters_are_removed_even_with_text_or_graphic_attachment(self):
        lines=[SourceLine(1,0,'I',(520,100,529,122)),SourceLine(1,1,'I',(520,200,529,222)),
            SourceLine(1,2,'I',(520,300,529,322)),SourceLine(1,3,'Dose 10 mg',(70,100,150,112)),
            SourceLine(1,4,'A',(70,400,78,412)),SourceLine(1,5,'Instruction à conserver',(90,400,250,412)),
            SourceLine(1,6,'x',(180,500,188,512)),SourceLine(1,7,'= 10 mg',(190,500,250,512)),
            SourceLine(1,8,'I',(70,600,78,612)),SourceLine(1,9,'Grade clinique',(350,600,450,612)),
            SourceLine(1,10,'A',(100,750,108,762)),SourceLine(1,11,'',(90,730,180,790))]
        self.assertEqual(set(native_cleaning(lines)),{0,1,2,4,6,8,10})

    def test_status_is_explicit_and_uses_existing_metadata_contract(self):
        lines=[SourceLine(1,0,"Ce médicament n'est plus autorisé"),SourceLine(2,0,'Voir autorisation')]
        q=dict(raw_sha256='a'*64,source_statuses=[],document_status=document_status(lines))
        assertion=status_assertions(q,'60000001')[0]
        self.assertEqual(assertion.source,'ema_pdf');self.assertEqual(assertion.snapshot_id,'a'*64)
        self.assertFalse(document_status([lines[1]]))

    def test_stacked_equation_is_png_candidate_but_plain_dose_is_not(self):
        with pymupdf.open() as pdf:
            p=pdf.new_page();p.insert_text((70,60),'Dose = 10 mg par jour.')
            p.insert_text((70,110),'Clairance =');p.insert_text((200,100),'140 - age')
            p.draw_line((195,105),(290,105));p.insert_text((200,120),'creatinine')
            lines=fixtures.AssemblyTests.graphic_lines(p)
            boxes=_formula_boxes(p,lines)
            self.assertEqual(len(boxes),1)
            self.assertGreater(boxes[0].y1,120);self.assertGreater(boxes[0].y0,65)

    def test_illustrated_grid_is_excluded_before_tables(self):
        from tests.test_bdpm_rcp_sections import PNG
        with pymupdf.open() as pdf:
            p=pdf.new_page();p.draw_rect(pymupdf.Rect(60,60,450,300))
            p.draw_line((250,60),(250,300));p.insert_image(pymupdf.Rect(80,85,190,180),stream=PNG)
            p.insert_text((270,110),'Instructions pratiques avec figure')
            p.insert_text((70,350),'La dose independante reste conservee.')
            lines=fixtures.AssemblyTests.graphic_lines(p)
            frames=_warning_boxes(p,lines,[pymupdf.Rect(60,60,450,300)],illustrated_only=True)
            self.assertTrue(frames)
            excluded=_automatic_figure_text(p,lines,[pymupdf.Rect(60,60,450,300)],[])
            self.assertTrue(any('Instructions' in lines[i]['text'] for i in excluded))
            self.assertFalse(any('independante' in lines[i]['text'] for i in excluded))

    def test_reference_list_needs_graphical_anchor_and_preserves_autonomous_text(self):
        from tests.test_bdpm_rcp_sections import PNG
        with pymupdf.open() as pdf:
            p=pdf.new_page();p.insert_image(pymupdf.Rect(70,100,200,250),stream=PNG)
            p.insert_text((230,120),'A. Capuchon protecteur');p.insert_text((230,160),'B. Corps du dispositif')
            p.insert_text((70,350),'Prendre 10 mg : instruction medicale independante.')
            p.insert_text((230,200),'4.2 Posologie et mode d’administration')
            p.insert_text((230,230),'4.3 Contre-indications')
            lines=fixtures.AssemblyTests.graphic_lines(p);excluded=_automatic_figure_text(p,lines,[],[])
            self.assertTrue(any('Capuchon' in lines[i]['text'] for i in excluded))
            self.assertTrue(any('Corps' in lines[i]['text'] for i in excluded))
            self.assertFalse(any('10 mg' in lines[i]['text'] for i in excluded))
            self.assertFalse(any('4.2' in lines[i]['text'] or '4.3' in lines[i]['text'] for i in excluded))
        with pymupdf.open() as pdf:
            p=pdf.new_page();p.insert_text((70,120),'A. Allergie');p.insert_text((70,160),'B. Condition medicale')
            self.assertFalse(_automatic_figure_text(p,fixtures.AssemblyTests.graphic_lines(p),[],[]))

    def test_alphabetic_reference_list_in_one_native_block_is_excluded_whole(self):
        from tests.test_bdpm_rcp_sections import PNG
        with pymupdf.open() as pdf:
            page=pdf.new_page();page.insert_image(pymupdf.Rect(70,100,200,250),stream=PNG)
            page.insert_textbox(pymupdf.Rect(230,110,480,200),'A) Flacon de poudre\nB) Seringue contenant le solvant\nC) Piston de seringue',fontsize=10)
            page.insert_text((70,350),'Ne pas depasser 10 mg : paragraphe independant.')
            lines=fixtures.AssemblyTests.graphic_lines(page);excluded=_automatic_figure_text(page,lines,[],[])
            for prefix in ('A)','B)','C)'):
                self.assertTrue(any(lines[i]['text'].startswith(prefix) for i in excluded))
            self.assertFalse(any('10 mg' in lines[i]['text'] for i in excluded))

    def test_raster_border_tile_does_not_turn_a_table_into_a_figure(self):
        import tempfile
        from drug_data_sync.bdpm.rcp_ema_sections import project_ema_pdf
        case=fixtures.ProjectionTests();case.setUp();self.addCleanup(case.doCleanups)
        case.install_rcp(image_bbox=(70,153,72.4,153.48))
        with tempfile.TemporaryDirectory() as folder:
            result=project_ema_pdf(case.fixture.path,case.fixture.sha,Path(folder))
        self.assertEqual(len(result.captures),2)
        self.assertFalse(any(d['code']=='figure_content_excluded' and d.get('policy')=='illustrated_structure'
                             for d in result.diagnostics))

    def test_real_adverse_table_with_raster_borders_is_preserved_in_png(self):
        import hashlib,json,sqlite3,tempfile
        from drug_data_sync.bdpm.rcp_ema_sections import project_ema_pdf,ProjectionReview,TableZone
        source=Path('ingested_data/medis29/medis35-robustness-2026-11-26/final-12/tremfya/reference.pdf')
        if not source.exists():self.skipTest('Local source unavailable')
        data=json.loads(Path('tests/fixtures/rcp_validation/medis35/scope-reviews/tremfya.json').read_text())
        zones=[TableZone(**(z|dict(page=2,bbox=tuple(z['bbox'])))) for z in data['tables'] if z['page']==6]
        self.assertTrue(zones)
        fixture=fixtures.test_ema_pdf.CatalogueSourceTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        with pymupdf.open(source) as original,pymupdf.open() as pdf:
            page=pdf.new_page();page.insert_text((40,40),'RÉSUMÉ DES CARACTÉRISTIQUES DU PRODUIT')
            page.insert_text((40,80),'4.8 Effets indésirables')
            pdf.insert_pdf(original,from_page=5,to_page=5);raw=pdf.tobytes()
        sha=hashlib.sha256(raw).hexdigest()
        with closing(sqlite3.connect(fixture.path)) as db,db:
            db.execute('UPDATE bdpm_rcp_document_raw SET sha256=?,content=?',(sha,raw))
            db.execute('UPDATE bdpm_rcp_acquisition SET sha256=?',(sha,))
            db.execute("UPDATE bdpm_cis_raw SET authorization_status='Autorisation active'")
        with tempfile.TemporaryDirectory() as folder:
            result=project_ema_pdf(fixture.path,sha,Path(folder),review=ProjectionReview(sha,tuple(zones)))
        lines=result.manifest['qualification']['source_lines']
        expected={i for i,l in enumerate(lines) if l['page']==2 and l['text'].strip() and l.get('bbox')
                  and any(pymupdf.Rect(z.bbox).contains(pymupdf.Rect(l['bbox'])) for z in zones)}
        self.assertGreater(len(expected),20)
        captured={i for c in result.captures for i in c['source_indices']}
        self.assertTrue(expected<=captured)
        removed={d['source_index'] for d in result.diagnostics if d['code']=='figure_content_excluded'}
        self.assertFalse(expected&removed)

    def test_withdrawn_ambiguity_excludes_only_ambiguous_text_and_keeps_status(self):
        import hashlib, sqlite3, tempfile
        from drug_data_sync.bdpm.rcp_ema_sections import project_ema_pdf
        fixture=fixtures.test_ema_pdf.CatalogueSourceTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        with pymupdf.open() as pdf:
            p=pdf.new_page();p.insert_text((30,40),'RÉSUMÉ DES CARACTÉRISTIQUES DU PRODUIT')
            p.insert_text((30,80),'4.2 Posologie et mode d’administration')
            p.insert_text((30,400),'Texte independant conserve : 10 mg.')
            p.insert_text((320,150),'Fragment en retour vertical ambigu.')
            p.insert_text((30,600),"Ce médicament n'est plus autorisé")
            raw=pdf.tobytes()
        sha=hashlib.sha256(raw).hexdigest()
        with closing(sqlite3.connect(fixture.path)) as db, db:
            db.execute('UPDATE bdpm_rcp_document_raw SET sha256=?,content=?',(sha,raw))
            db.execute('UPDATE bdpm_rcp_acquisition SET sha256=?',(sha,))
        with tempfile.TemporaryDirectory() as folder:
            result=project_ema_pdf(fixture.path,sha,Path(folder))
        text=' '.join(c.text for section in result.documents[0].sections for c in section.content if c.type=='text')
        self.assertIn('10 mg',text);self.assertNotIn('Fragment en retour',text)
        self.assertTrue(any(s.source=='ema_pdf' for s in result.documents[0].status_assertions))
        self.assertTrue(any(d['code']=='withdrawn_ambiguous_content_excluded' and not d['blocking'] for d in result.diagnostics))
        self.assertFalse(any(d['code']=='native_order_review' for d in result.diagnostics))
        with closing(sqlite3.connect(fixture.path)) as db, db:
            self.assertEqual(db.execute('SELECT content FROM bdpm_rcp_document_raw').fetchone()[0],raw)

    def test_real_fraction_keeps_adjacent_medical_paragraphs_in_text(self):
        import hashlib,sqlite3,tempfile
        from drug_data_sync.bdpm.rcp_ema_sections import project_ema_pdf
        from tests.support.medis35 import literal
        source=Path('ingested_data/medis29/medis35-robustness-2026-11-26/final-20/pregabalin-zentiva/reference.pdf')
        if not source.exists():self.skipTest('Local source unavailable')
        fixture=fixtures.test_ema_pdf.CatalogueSourceTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        with pymupdf.open(source) as original,pymupdf.open() as pdf:
            pdf.insert_pdf(original,from_page=4,to_page=4)
            raw=pdf.tobytes()
        sha=hashlib.sha256(raw).hexdigest()
        with closing(sqlite3.connect(fixture.path)) as db,db:
            db.execute('UPDATE bdpm_rcp_document_raw SET sha256=?,content=?',(sha,raw))
            db.execute('UPDATE bdpm_rcp_acquisition SET sha256=?',(sha,))
            db.execute("UPDATE bdpm_cis_raw SET authorization_status='Autorisation active'")
        with tempfile.TemporaryDirectory() as folder:
            result=project_ema_pdf(fixture.path,sha,Path(folder))
        text=' '.join(c.text for section in result.documents[0].sections for c in section.content if c.type=='text' or c.type=='heading')
        self.assertTrue(literal(text,'comme indiqué dans le tableau 1, calculée selon la formule suivante'))
        self.assertTrue(literal(text,'La prégabaline est éliminée efficacement du plasma par hémodialyse'))
        self.assertTrue(any(d['code']=='formula_png' for d in result.diagnostics))

    def test_cleaned_heading_audit_skips_native_blank_lines_without_waiving_values(self):
        from tests.support.medis35 import projection_audit
        from drug_data_sync.bdpm.rcp_ema_qualification import EmaDocument
        from drug_data_sync.bdpm.rcp_sections import Section,Text
        raw='dLdLdLdLdLdLmLdLdLdLdLdLmL1.'
        source=[dict(page=1,text=t,bbox=[70,10+i*14,500,22+i*14]) for i,t in enumerate(
            [raw,' ','DÉNOMINATION DU MÉDICAMENT','Dose 10 mg'])]
        q=dict(raw_sha256='a'*64,source_lines=source,source_cleaning={'0':dict(text='1.',policy='repetitive_nonlexical_sequence')})
        doc=EmaDocument(document_id='EMA-RCP-60000001',cis='60000001',cis_associations=['60000001'],
            source_url='local',raw_path='local',sections=[Section(number='1',title='DÉNOMINATION DU MÉDICAMENT',content=[Text(text='Dose 10 mg')])])
        common=dict(page=1,source_index=0,text=raw,native_bbox=source[0]['bbox'],blocking=False)
        cleaned=dict(**common,code='native_text_cleaned',raw_sha256='a'*64,normalized_text='1.',policy='repetitive_nonlexical_sequence')
        heading=dict(**common,code='heading_punctuation_normalized',input_text='1.',normalized_text='1')
        artifact=dict(documents=[doc],captures=[],manifest=dict(qualification=q),diagnostics=[cleaned,heading])
        self.assertEqual(projection_audit(artifact)[0]['missing_tokens'],0)
        heading['normalized_text']='10'
        with self.assertRaisesRegex(ValueError,'normalization result'):projection_audit(artifact)

    def test_cleaning_audit_rejects_unverified_replacement(self):
        from tests.support.medis35 import projection_audit
        from drug_data_sync.bdpm.rcp_ema_qualification import EmaDocument
        from drug_data_sync.bdpm.rcp_sections import Section,Text
        doc=EmaDocument(document_id='EMA-RCP-60000001',cis='60000001',cis_associations=['60000001'],
            source_url='local',raw_path='local',sections=[Section(number='1',title='Titre',content=[Text(text='Dose 10 mg')])])
        source=dict(page=1,text='x',bbox=[500,100,510,112])
        q=dict(raw_sha256='a'*64,source_lines=[source],source_cleaning={'0':dict(text='',policy='isolated_unattached_character')})
        issue=dict(code='native_text_cleaned',blocking=False,raw_sha256='a'*64,source_index=0,**source,
                   native_bbox=source['bbox'],normalized_text='',policy='isolated_unattached_character')
        a=dict(documents=[doc],manifest=dict(qualification=q),diagnostics=[issue],captures=[])
        projection_audit(a)
        issue['normalized_text']='Dose 100 mg'
        with self.assertRaisesRegex(ValueError,'cleaning trace'):projection_audit(a)


class RealResidualTests(unittest.TestCase):
    def test_residual_pages_without_document_specific_conditions(self):
        root=Path('ingested_data/medis29/medis35-robustness-2026-11-26/final-20')
        cases=[('zalasta',61),('darunavir-krka',100),('pregabalin-zentiva',5),('elocta',5),('elocta',69),
               ('insuman',357),('aranesp',235),('advate',16),('alofisel',17)]
        if not all((root/n/'reference.pdf').exists() for n,_ in cases):self.skipTest('Local sample unavailable')
        for name,number in cases:
            with self.subTest(name=name,page=number),pymupdf.open(root/name/'reference.pdf') as pdf:
                page=pdf[number-1];lines=fixtures.AssemblyTests.graphic_lines(page)
                if name in ('zalasta','darunavir-krka','advate'):
                    source=[SourceLine(number,i,l['text'],tuple(l['fragments'][0]['locator']['bbox'])) for i,l in enumerate(lines)]
                    cleaned=native_cleaning(source)
                    self.assertTrue(cleaned)
                    if name=='advate':self.assertIn(('1.','repetitive_nonlexical_sequence'),cleaned.values())
                    else:self.assertTrue(all(i in cleaned for i,l in enumerate(lines) if l['text'].strip()=='I'))
                elif name=='pregabalin-zentiva':
                    boxes=_formula_boxes(page,lines)
                    self.assertEqual(len(boxes),1)
                    self.assertLess(boxes[0].y1,430)
                elif name in ('insuman','aranesp'):
                    excluded=_automatic_figure_text(page,lines,[],[])
                    self.assertTrue(excluded)
                    expected='Conservez' if name=='insuman' else 'Partie supérieure du bras'
                    self.assertTrue(any(expected in lines[i]['text'] for i in excluded))
                    if name=='insuman':
                        self.assertTrue(any('capuchon intérieur' in lines[i]['text'] for i in excluded))
                elif name=='alofisel':
                    self.assertTrue(document_status([SourceLine(number,i,l['text']) for i,l in enumerate(lines)]))
                elif name=='elocta' and number==69:
                    excluded=_automatic_figure_text(page,lines,[],[])
                    for prefix in tuple(c+')' for c in 'ABCDEFGH'):
                        self.assertTrue(any(lines[i]['text'].startswith(prefix) for i in excluded))
                elif name=='elocta':
                    boxes=_column_table_boxes(page,[l|{'span_kind':'rcp'} for l in lines],[])
                    self.assertTrue(boxes)
