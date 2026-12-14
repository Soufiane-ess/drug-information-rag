"""Generalized EMA geometry/context regressions; no medicine-specific rules."""
from pathlib import Path
import unittest

import pymupdf

from drug_data_sync.bdpm.rcp_ema_qualification import SourceLine, segment, EmaDocument, native_cleaning
from drug_data_sync.bdpm.rcp_ema_sections import (
    _automatic_figure_text, _column_table_boxes, _warning_boxes, _page_number_exclusions,
    _complete_table_notes, _ink_box, _has_table_columns, _ruled_table_boxes,
    ema_structure_issues, section_heading,
)
from drug_data_sync.bdpm.rcp_sections import Section, REQUIRED
from tests import test_ema_sections as sections_tests
from tests.test_ema_sections import event

SHA='a'*64


class RobustnessTests(unittest.TestCase):
    def test_only_oversized_dash_overlapping_multiple_text_rows_is_removed(self):
        lines = [
            SourceLine(1,0,'Forme pharmaceutique et contenu',(104,103,330,118)),
            SourceLine(1,1,'42 comprimés pelliculés',(70,127,245,143)),
            SourceLine(1,2,'–',(180,86,203,157)),
            SourceLine(1,3,'-',(58,127,64,143)),
            SourceLine(1,4,'-', (38,86,55,157)),
            SourceLine(1,5,'Condition – autre information',(70,175,250,190)),
            SourceLine(2,0,'−',(180,86,203,157)),
        ]
        self.assertEqual(native_cleaning(lines), {2:('', 'oversized_overlapping_dash')})

    def test_higher_footer_and_nonconsecutive_recurrence_still_require_isolation(self):
        with pymupdf.open() as pdf:
            lines=[]
            for page in range(1,7):
                pdf.new_page(width=600,height=800)
                if page%2:
                    lines.append(dict(page=page,native_line=0,text=str(page),bbox=[296,734,304,746]))
            self.assertEqual(len(_page_number_exclusions(pdf,lines)),3)
            lines.append(dict(page=3,native_line=1,text='mg',bbox=[310,734,328,746]))
            self.assertEqual(set(_page_number_exclusions(pdf,lines)), {0,2})

    def test_wrapped_internal_reference_is_not_a_documentary_boundary(self):
        lines=[SourceLine(1,0,'RÉSUMÉ DES CARACTÉRISTIQUES DU PRODUIT'),
            SourceLine(2,0,'Veuillez consulter le', (350,100,480,112)),
            SourceLine(2,1,'Résumé des Caractéristiques', (350,114,480,126)),
            SourceLine(2,2,'du produit', (350,128,405,140)),
            SourceLine(2,3,'d’un autre traitement pour plus d’informations.',(350,142,500,154))]
        self.assertEqual(len([s for s in segment(lines,SHA) if s.kind=='rcp']),1)
        genuine=[SourceLine(1,0,'RÉSUMÉ DES CARACTÉRISTIQUES',(100,100,400,112)),
            SourceLine(1,1,'DU PRODUIT',(100,114,250,126)),
            SourceLine(1,2,'1. Dénomination du médicament',(70,180,300,192))]
        self.assertEqual(segment(genuine,SHA)[0].kind,'rcp')

    def test_summary_reference_at_end_of_sentence_does_not_restart_rcp(self):
        title = 'Résumé des Caractéristiques du Produit'
        original = SourceLine(1,0,title)
        for preceding in ('Les précautions sont décrites dans le', 'Lire également le'):
            with self.subTest(preceding=preceding):
                lines = [original, SourceLine(2,0,preceding,(70,100,250,112)),
                    SourceLine(2,1,title+'.',(70,114,285,126)),
                    SourceLine(2,2,'Adaptation posologique',(70,146,205,158))]
                self.assertEqual([(s.start,s.kind) for s in segment(lines,SHA)], [(0,'rcp')])
        same_row = [original, SourceLine(2,0,'Se reporter au',(70,100,148,112)),
                    SourceLine(2,1,title,(151,100,365,112))]
        self.assertEqual([(s.start,s.kind) for s in segment(same_row,SHA)], [(0,'rcp')])

    def test_standalone_summary_after_completed_paragraph_is_a_boundary(self):
        lines = [SourceLine(1,0,'Annexe II'),
                 SourceLine(2,0,'Le paragraphe précédent est terminé.',(70,100,250,112)),
                 SourceLine(2,1,'Résumé des Caractéristiques du Produit.',(70,114,285,126)),
                 SourceLine(2,2,'1. Dénomination du médicament',(70,140,285,152))]
        self.assertEqual([(s.start,s.kind) for s in segment(lines,SHA)], [(0,'annex'),(2,'rcp')])

    def test_title_variant_and_repeated_rcp_sequence_keep_real_missing_section_blocking(self):
        self.assertIsNotNone(section_heading([event('9.'),event('DATE DE LA PREMIÈRE AUTORISATION')],0))
        doc=EmaDocument(document_id='EMA-RCP-60000001',cis='60000001',cis_associations=['60000001'],
            source_url='local',raw_path='local',sections=[Section(number=n,title=n) for n in REQUIRED]*2)
        self.assertFalse(ema_structure_issues(doc))
        doc.sections=[Section(number=n,title=n) for n in REQUIRED]+[
            Section(number=n,title=n) for n in REQUIRED if n!='1']
        issues=ema_structure_issues(doc,source_sections=set(REQUIRED))
        self.assertTrue(any(i.code=='missing_section' and i.section=='1' and i.blocking for i in issues))
        self.assertFalse(any(i.code in ('duplicate_section','section_order') for i in issues))

    def test_borderless_table_bounds_complete_wrapped_cells_and_preserve_prose(self):
        with pymupdf.open() as pdf:
            page=pdf.new_page()
            page.insert_text((70,80),'Poids');page.insert_text((280,80),'Dose')
            for row,y in enumerate((110,145,180)):
                page.insert_text((70,y),f'{row+10} kg')
                page.insert_text((280,y),f'{row+1} mg si condition')
            page.insert_text((280,194),'et uniquement apres verification.')
            page.insert_text((70,212),'Population pediatrique')
            page.insert_text((70,235),'Ne pas utiliser si allergie : paragraphe medical independant.')
            lines=[l|{'span_kind':'rcp'} for l in sections_tests.AssemblyTests.graphic_lines(page)]
            boxes=_column_table_boxes(page,lines,[])
            self.assertEqual(len(boxes),1)
            self.assertLess(boxes[0].y0,80)
            self.assertGreater(boxes[0].y1,194)
            self.assertLess(boxes[0].y1,201)

    def test_numbered_list_and_full_width_prose_are_not_text_tables(self):
        for marker in ('1.','•','\uf0b7','o','–','a)','b.','A)'):
            with self.subTest(marker=marker),pymupdf.open() as pdf:
                page=pdf.new_page()
                for n,y in enumerate((100,130,160),1):
                    page.insert_text((70,y),str(n)+'.')
                    page.insert_text((130,y),'Consigne autonome a conserver entierement.')
                lines=[l|{'span_kind':'rcp'} for l in sections_tests.AssemblyTests.graphic_lines(page)]
                for line in lines:
                    if line['text'].strip().rstrip('.').isdigit():line['text']=marker
                self.assertEqual(_column_table_boxes(page,lines,[]),[])

    def test_table_note_is_complete_but_independent_paragraph_is_outside(self):
        with pymupdf.open() as pdf:
            page=pdf.new_page()
            page.insert_text((70,305),'* Note du tableau a conserver')
            page.insert_text((70,319),'avec toutes ses conditions.')
            page.insert_text((70,355),'Le traitement medical independant reste en texte.')
            lines=sections_tests.AssemblyTests.graphic_lines(page)
            box=_complete_table_notes(pymupdf.Rect(75,100,450,300),page,lines)
            self.assertGreater(box.y1,319);self.assertLess(box.y1,340)
            fragment=dict(locator=dict(bbox=[70,100,530,112]),chars=[
                dict(c='1',bbox=[70,100,76,112]),dict(c=' ',bbox=[76,100,530,112])])
            ink=_ink_box(fragment,page)
            self.assertEqual((ink.x0,ink.y0,ink.x1,ink.y1),(70,100,76,112))

    def test_framed_numbered_heading_is_not_a_table_column(self):
        with pymupdf.open() as pdf:
            page=pdf.new_page();box=pymupdf.Rect(60,60,530,120)
            page.draw_rect(box)
            page.insert_text((70,90),'1.')
            page.insert_text((100,90),'DENOMINATION DU MEDICAMENT')
            lines=sections_tests.AssemblyTests.graphic_lines(page)
            self.assertFalse(_has_table_columns(box,lines))
            self.assertEqual(_ruled_table_boxes(page,lines,[]),[])
            lines[0]['text']='1'
            self.assertFalse(_has_table_columns(box,lines))
            # Bare numeric measurements with their units remain valid cells.
            lines[0]['text']='10';lines[1]['text']='Dose en mg'
            self.assertTrue(_has_table_columns(box,lines))

    def test_ruled_table_keeps_columns_with_a_narrow_gutter(self):
        def cell(text,box):
            return dict(text=text,fragments=[dict(kind='text',text=text,locator=dict(bbox=box))])
        lines=[cell('Peu fréquent',[70,90,130,102]),cell('Réaction allergique',[135,90,250,102])]
        self.assertTrue(_has_table_columns(pymupdf.Rect(65,80,260,120),lines))

    def test_parallel_figure_captions_do_not_become_borderless_tables(self):
        import hashlib,sqlite3,tempfile
        from contextlib import closing
        from tests.test_bdpm_rcp_sections import PNG
        from drug_data_sync.bdpm.rcp_ema_sections import project_ema_pdf
        fixture=sections_tests.test_ema_pdf.CatalogueSourceTests();fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        with pymupdf.open() as pdf:
            page=pdf.new_page(width=600,height=800)
            page.insert_text((40,40),'RÉSUMÉ DES CARACTÉRISTIQUES DU PRODUIT')
            for x,number in [(70,1),(320,2)]:
                page.insert_image(pymupdf.Rect(x,80,x+150,200),stream=PNG)
                page.insert_textbox(pymupdf.Rect(x,205,x+170,270),
                    f'Figure {number} :\nSeringue avec protection\nInstruction associee',fontsize=9)
            page.insert_text((70,320),'Ne pas depasser 10 mg : consigne independante.')
            raw=pdf.tobytes()
        sha=hashlib.sha256(raw).hexdigest()
        with closing(sqlite3.connect(fixture.path)) as db,db:
            db.execute('UPDATE bdpm_rcp_document_raw SET sha256=?,content=?',(sha,raw))
            db.execute('UPDATE bdpm_rcp_acquisition SET sha256=?',(sha,))
        with tempfile.TemporaryDirectory() as tmp:
            result=project_ema_pdf(fixture.path,sha,Path(tmp))
        self.assertEqual(result.captures,[])
        text=' '.join(c.text for s in result.documents[0].sections for c in s.content if c.type=='text')
        self.assertIn('Ne pas depasser 10 mg',text)
        self.assertNotIn('Instruction associee',text)

    def test_frame_assembled_in_one_path_and_white_background_decoration(self):
        from tests.test_bdpm_rcp_sections import PNG
        with pymupdf.open() as pdf:
            page=pdf.new_page();shape=page.new_shape()
            for a,b in [((60,60),(430,60)),((430,60),(430,300)),((430,300),(60,300)),((60,300),(60,60))]:
                shape.draw_line(a,b)
            shape.finish(color=(0,0,0));shape.commit()
            page.draw_rect(pymupdf.Rect(250,100,480,160),color=None,fill=(1,1,1))
            page.insert_image(pymupdf.Rect(80,90,180,170),stream=PNG)
            page.insert_text((80,200),'Preparez le dispositif avant utilisation.')
            page.insert_text((80,220),'Important : suivre les instructions.')
            page.insert_text((80,360),'La dose medicale independante reste conservee.')
            lines=sections_tests.AssemblyTests.graphic_lines(page)
            boxes=_warning_boxes(page,lines,[])
            self.assertTrue(any(b.contains(pymupdf.Rect(80,190,300,225)) for b in boxes))
            excluded=_automatic_figure_text(page,lines,[],[])
            self.assertTrue(any('Preparez' in lines[i]['text'] for i in excluded))
            self.assertFalse(any('independante' in lines[i]['text'] for i in excluded))
            self.assertTrue(_automatic_figure_text(page,lines,[pymupdf.Rect(60,60,430,300)],[]))

    def test_leader_annotation_is_whole_paragraph_not_whole_native_block(self):
        def line(text,box,kind='text'):
            return dict(text=text,block=1,fragments=[dict(kind=kind,text=text,size=10,locator=dict(bbox=box))])
        with pymupdf.open() as pdf:
            page=pdf.new_page();page.draw_line((180,180),(450,180))
            lines=[line('',[100,100,200,180],'image'),
                line('4. Tourner le dispositif puis poursuivre cette consigne',[220,185,490,197]),
                line('sans supprimer sa derniere ligne.',[220,198,360,210]),
                line(' ',[70,225,75,237]),
                line('La dose medicale independante reste entiere.',[70,245,410,257])]
            excluded=_automatic_figure_text(page,lines,[],[])
            self.assertIn(1,excluded);self.assertIn(2,excluded);self.assertNotIn(4,excluded)


class RealGeneralizationTests(unittest.TestCase):
    def test_new_table_and_panel_cases_use_geometry_not_identity(self):
        root=Path('ingested_data/medis29/medis35-generalization-2026-11-26/run-01')
        cases=[('afstyla',16,'seringue en tirant'),('prezista',165,'Tirer le piston'),
               ('opfolda',3,'cipaglucosidase alfa.'),('aranesp',218,'appropriés pour vous')]
        if not all((root/n/'reference.pdf').exists() for n,_,_ in cases):
            self.skipTest('Local generalization sources unavailable')
        for name,number,expected in cases:
            with self.subTest(name=name),pymupdf.open(root/name/'reference.pdf') as pdf:
                page=pdf[number-1];lines=sections_tests.AssemblyTests.graphic_lines(page)
                excluded=_automatic_figure_text(page,lines,[],[])
                self.assertTrue(any(expected in lines[i]['text'] for i in excluded))
                if name=='afstyla':
                    self.assertFalse(any('ne doit pas être diluée' in lines[i]['text'] for i in excluded))
                if name=='prezista':
                    self.assertFalse(any('Ne prenez pas de dose double' in lines[i]['text'] for i in excluded))
        for name,number,expected_bottom in [('vaniqa',4,740),('refacto-af',5,420)]:
            with self.subTest(name=name),pymupdf.open(root/name/'reference.pdf') as pdf:
                page=pdf[number-1];lines=[l|{'span_kind':'rcp'} for l in sections_tests.AssemblyTests.graphic_lines(page)]
                boxes=_column_table_boxes(page,lines,[])
                self.assertTrue(any(b.y1>expected_bottom for b in boxes))
                if name=='vaniqa':self.assertTrue(all(b.y1<750 for b in boxes))
        alofisel=root/'alofisel'/'reference.pdf'
        if alofisel.exists():
            with pymupdf.open(alofisel) as pdf:
                page=pdf[2]
                lines=[l|{'span_kind':'rcp'} for l in sections_tests.AssemblyTests.graphic_lines(page)]
                self.assertEqual(_ruled_table_boxes(page,lines,[]),[])
                self.assertEqual(_column_table_boxes(page,lines,[]),[])
        known=Path('ingested_data/medis29/medis35-generic-exclusions-2026-11-26/run-02/tremfya/reference.pdf')
        if known.exists():
            with pymupdf.open(known) as pdf:
                page=pdf[238]
                lines=[l|{'span_kind':'notice'} for l in sections_tests.AssemblyTests.graphic_lines(page)]
                self.assertEqual(_ruled_table_boxes(page,lines,[]),[])
                self.assertEqual(_column_table_boxes(page,lines,[]),[])
        mozobil=known.parent.parent/'mozobil'/'reference.pdf'
        if mozobil.exists():
            with pymupdf.open(mozobil) as pdf:
                page=pdf[6];lines=sections_tests.AssemblyTests.graphic_lines(page)
                finder=page.find_tables(use_layout=False)
                self.assertIsNotNone(finder)
                assert finder is not None
                self.assertTrue(any(_has_table_columns(pymupdf.Rect(t.bbox),lines) for t in finder.tables))


if __name__=='__main__':
    unittest.main()
