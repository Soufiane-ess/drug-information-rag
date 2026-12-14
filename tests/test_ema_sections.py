from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pymupdf

from drug_data_sync.bdpm.rcp_ema_qualification import EmaDocument
from drug_data_sync.bdpm.rcp_ema_sections import (
    Projection, ProjectionReview, TableZone, FigureZone, project_ema_pdf, adverse_rows,
    script_text, section_heading, _assemble, _validate_review, _capture, _order_position,
    ema_structure_issues, source_section_numbers,
    _administrative_lines, _ambiguous_graphic_lines, _automatic_figure_text, _captioned_vector_regions,
    _ruled_table_boxes, _vector_graphic_boxes,
)
from drug_data_sync.bdpm.rcp_sections import Text, TableImage, Heading
from tests import test_ema_pdf

SHA='a'*64


def event(text,page=1,block=0,styled=False):
    return dict(kind='line',text=text,page=page,block=block,styled=styled)


class AssemblyTests(unittest.TestCase):
    def test_visual_order_uses_inline_bullets_without_accepting_columns(self):
        from drug_data_sync.bdpm.rcp_ema_sections import _simple_visual_order
        with pymupdf.open() as pdf:
            page = pdf.new_page()
            page.insert_text((60,500),'Paragraphe final.')
            page.insert_text((220,100),'•')
            page.insert_text((238,100),'Consigne en tête de page.')
            lines = []
            for block in page.get_text('dict')['blocks']:
                for line in block.get('lines', []):
                    lines.append(dict(page=1,native_bbox=line['bbox'],
                                      text=''.join(s['text'] for s in line['spans'])))
            order = _simple_visual_order(page,lines,list(range(len(lines))))
            self.assertEqual(order,[1,2,0])
            lines[1]['text'] = 'autre colonne'
            self.assertIsNone(_simple_visual_order(page,lines,list(range(len(lines)))))

    @staticmethod
    def graphic_lines(page):
        result=[]
        for bi,block in enumerate(page.get_text('dict')['blocks']):
            if block['type']==1:
                result.append(dict(block=bi,text='',fragments=[dict(kind='image',text='',locator=dict(bbox=list(block['bbox'])))]))
            else:
                for line in block['lines']:
                    fs=[dict(kind='text',text=s['text'],size=s['size'],locator=dict(bbox=list(s['bbox']))) for s in line['spans']]
                    result.append(dict(block=bi,text=''.join(f['text'] for f in fs),fragments=fs))
        return result

    def test_generic_warning_boxes_shift_scale_and_preserve_plain_warning(self):
        for x,y,scale in [(40,80,1),(110,210,1.4)]:
            with self.subTest(x=x,y=y,scale=scale),pymupdf.open() as pdf:
                page=pdf.new_page();box=pymupdf.Rect(x,y,x+200*scale,y+40*scale)
                page.draw_rect(box,color=(0,0,0));page.insert_text((x+5,y+15),'ATTENTION : dose a verifier',fontsize=10)
                page.insert_text((x,y+90),'ATTENTION : paragraphe medical independant',fontsize=10)
                lines=self.graphic_lines(page);excluded=_automatic_figure_text(page,lines,[],[])
                self.assertEqual([lines[i]['text'] for i in excluded],['ATTENTION : dose a verifier'])
                self.assertTrue(_automatic_figure_text(page,lines,[box],[]))

    def test_open_illustrated_columns_detected_without_title(self):
        from drug_data_sync.bdpm.rcp_ema_sections import _warning_boxes
        from tests.test_bdpm_rcp_sections import PNG
        with pymupdf.open() as pdf:
            page = pdf.new_page()
            for x in (80, 200, 320):
                page.draw_line((x,100),(x,170))
                page.draw_line((x,170),(x,260))
            page.insert_text((90,210),'Étape suivante')
            page.insert_text((210,210),'Vérification')
            page.insert_text((90,290),'Paragraphe indépendant')
            page.insert_image(pymupdf.Rect(95,120,160,165),stream=PNG)
            self.assertFalse(_warning_boxes(page,self.graphic_lines(page),[],illustrated_only=True))
            page.insert_image(pymupdf.Rect(215,120,280,165),stream=PNG)
            boxes = _warning_boxes(page,self.graphic_lines(page),[],illustrated_only=True)
            self.assertEqual(boxes,[pymupdf.Rect(80,100,320,260)])
            self.assertFalse(boxes[0].intersects(page.search_for('Paragraphe indépendant')[0]))

    def test_isolated_punctuation_at_figure_edge_preserves_adjacent_instruction(self):
        from tests.test_bdpm_rcp_sections import PNG
        with pymupdf.open() as pdf:
            page = pdf.new_page()
            page.insert_image(pymupdf.Rect(90,100,240,230), stream=PNG)
            page.insert_text((265,130),'Étape 1. Consigne indépendante.')
            lines = self.graphic_lines(page)
            for block, box in ((20,[120,80,150,145]), (21,[275,165,280,175])):
                lines.append(dict(block=block, text=',', fragments=[
                    dict(kind='text', text=',', size=40, locator=dict(bbox=box))]))
            excluded = _automatic_figure_text(page, lines, [], [])
            self.assertEqual(excluded, {len(lines)-2:'isolated_punctuation_inside_figure'})

    def test_coloured_frame_and_illustrated_panel_exclude_all_enclosed_text(self):
        with pymupdf.open() as pdf:
            page=pdf.new_page();page.draw_rect(pymupdf.Rect(40,60,350,100),color=(1,0,0))
            page.insert_text((50,80),'Alerte sans mot cle ni notion de redondance')
            from tests.test_bdpm_rcp_sections import PNG
            page.insert_image(pymupdf.Rect(80,160,380,260),stream=PNG,keep_proportion=False)
            page.insert_text((90,180),'Administrer 75 mg puis consulter les instructions')
            page.insert_text((50,320),'Administrer 75 mg uniquement sous condition')
            lines=self.graphic_lines(page);excluded=_automatic_figure_text(page,lines,[],[])
            texts=[lines[i]['text'] for i in excluded]
            self.assertTrue(any('Alerte' in t for t in texts));self.assertTrue(any('puis consulter' in t for t in texts))
            self.assertFalse(any('sous condition' in t for t in texts))

    def test_caption_linked_instructions_generalize_to_another_label_and_position(self):
        with pymupdf.open() as pdf:
            page=pdf.new_page()
            from tests.test_bdpm_rcp_sections import PNG
            page.insert_image(pymupdf.Rect(200,100,400,180),stream=PNG,keep_proportion=False)
            page.insert_text((200,200),'Figure Z : exemple')
            page.insert_text((220,220),'Dans ce cas, verifier le dispositif')
            page.insert_text((220,235),'Ne pas utiliser (voir figure Z).')
            page.insert_text((50,300),'Preparation independante : conserver la dose prescrite')
            lines=self.graphic_lines(page);excluded=_automatic_figure_text(page,lines,[],[])
            texts=[lines[i]['text'] for i in excluded]
            self.assertTrue(any('Dans ce cas' in t for t in texts));self.assertTrue(any('Ne pas utiliser' in t for t in texts))
            self.assertFalse(any('Preparation independante' in t for t in texts))

    def test_associated_instruction_crossing_geometric_limit_is_kept_whole(self):
        def line(text,box,block,kind='text'):
            return dict(text=text,block=block,fragments=[dict(kind=kind,text=text,size=11,locator=dict(bbox=box))])
        with pymupdf.open() as pdf:
            page=pdf.new_page()
            lines=[line('',[100,100,300,200],0,'image'),line('Figure X : dispositif',[100,215,270,230],1),
                line('•',[110,250,115,262],2),line('Tourner (voir figure X) puis',[130,250,280,262],2),
                line('continuer sans couper cette instruction.',[130,320,290,332],2)]
            excluded=_automatic_figure_text(page,lines,[],[])
            self.assertNotIn(2,excluded);self.assertNotIn(3,excluded);self.assertNotIn(4,excluded)

    def test_seven_real_panels_are_detected_without_identity_or_review_input(self):
        root=Path('ingested_data/medis29/medis35-scope-2026-11-26/replay-04')
        cases=[('hyrimoz',194,'NE PAS UTILISER'),('hyrimoz',238,'NE PAS UTILISER'),
            ('trisenox',28,'NOUVELLE CONCENTRATION'),('trisenox',30,'NOUVELLE CONCENTRATION'),
            ('trisenox',43,'NOUVELLE CONCENTRATION'),('tysabri',57,'Utiliser 2 seringues'),('tysabri',63,'Utiliser 2 seringues')]
        if not all((root/name/'reference.pdf').exists() for name,_,_ in cases):self.skipTest('Local frozen PDF fixtures unavailable')
        for name,number,expected in cases:
            with self.subTest(name=name,page=number),pymupdf.open(root/name/'reference.pdf') as pdf:
                page=pdf[number-1];lines=self.graphic_lines(page);excluded=_automatic_figure_text(page,lines,[],[])
                self.assertTrue(any(expected in lines[i]['text'] for i in excluded))
                if name=='hyrimoz':
                    self.assertTrue(any('NON ACTIVÉE' in lines[i]['text'] for i in excluded))
                    self.assertTrue(any('est ACTIVÉE' in lines[i]['text'] for i in excluded))
                    self.assertFalse(any('Préparation de la seringue' in lines[i]['text'] for i in excluded))
                if name=='tysabri':self.assertTrue(any('Dose complète' in lines[i]['text'] for i in excluded))

    def test_directory_scope_keeps_medical_instructions_and_rcp_text_outside(self):
        def line(text,x,y,kind='notice'):
            return dict(text=text,span_kind=kind,fragments=[dict(kind='text',text=text,locator=dict(bbox=[x,y,x+150,y+12]))])
        lines=[line('Tél: +33 123456789',70,200),line('Tel: +49 123456789',300,300),
            line('Suomi/Finland',300,270),line('Injecter uniquement après vérification.',70,250)]
        self.assertIn(2,_administrative_lines(lines));self.assertNotIn(3,_administrative_lines(lines))
        for l in lines:l['span_kind']='rcp'
        self.assertEqual(_administrative_lines(lines),set())

    def test_caption_and_labels_excluded_but_autonomous_medical_instruction_preserved(self):
        def line(text,box,block,kind='text'):
            return dict(text=text,block=block,fragments=[dict(kind=kind,text=text,size=11,locator=dict(bbox=box))])
        with pymupdf.open() as pdf:
            page=pdf.new_page()
            page.draw_line((200,155),(320,155))
            lines=[line('',[100,100,300,250],0,'image'),line('Figure A : exemple',[100,260,260,273],1),
                line('Repère',[120,120,170,133],2),line('Injecter 10 mg uniquement si la condition est remplie.',[110,280,290,293],3),
                line('Dose complète : 300 mg',[110,295,290,308],3),
                line('Instruction autonome après la figure.',[70,330,400,343],4)]
            excluded=_automatic_figure_text(page,lines,[],[])
            self.assertIn(1,excluded);self.assertIn(2,excluded)
            self.assertNotIn(3,excluded);self.assertNotIn(4,excluded);self.assertNotIn(5,excluded)
            self.assertNotIn(2,_automatic_figure_text(page,lines,[pymupdf.Rect(90,90,310,255)],[]))

    def test_open_sided_grid_is_bounded_without_absorbing_following_prose(self):
        with pymupdf.open() as pdf:
            page=pdf.new_page()
            for y in (100,130,160):page.draw_line((70,y),(450,y))
            def line(text,box):return dict(text=text,fragments=[dict(kind='text',text=text,locator=dict(bbox=box))])
            lines=[line('Poids',[80,110,150,123]),line('Dose',[260,110,310,123]),
                   line('15 kg',[80,140,150,153]),line('10 mg',[260,140,310,153]),
                   line('Ne pas utiliser si allergie.',[70,180,350,193])]
            boxes=_ruled_table_boxes(page,lines,[])
            self.assertEqual(len(boxes),1)
            self.assertTrue(boxes[0].contains(pymupdf.Rect(80,140,310,153)))
            self.assertLess(boxes[0].y1,180)

    def test_boxed_autonomous_instruction_is_not_misclassified_as_table(self):
        with pymupdf.open() as pdf:
            page=pdf.new_page();page.draw_rect(pymupdf.Rect(70,100,450,160))
            lines=[dict(text='Conserver au réfrigérateur.',fragments=[dict(kind='text',text='Conserver au réfrigérateur.',
                locator=dict(bbox=[80,115,330,130]))])]
            self.assertEqual(_ruled_table_boxes(page,lines,[]),[])

    def test_percentages_inside_grid_are_not_mistaken_for_graph_axis_ticks(self):
        def line(text,box):
            return dict(text=text,fragments=[dict(kind='text',text=text,locator=dict(bbox=box))])
        with pymupdf.open() as pdf:
            page=pdf.new_page();page.draw_rect(pymupdf.Rect(100,100,400,250))
            values=[line(f'{n} %',[150,y,180,y+10]) for n,y in [(0,120),(20,160),(40,200)]]
            label=line('semaines',[220,230,270,240])
            self.assertEqual(_vector_graphic_boxes(page,[*values,label]),[])
            ticks=[line(f'{n} %',[70,y,98,y+10]) for n,y in [(0,120),(20,160),(40,200)]]
            self.assertEqual(len(_vector_graphic_boxes(page,[*ticks,label])),1)

    def test_graph_with_decimal_ticks_keeps_table_and_excludes_internal_legend(self):
        with pymupdf.open() as pdf:
            page = pdf.new_page()
            page.draw_rect(page.rect)
            page.draw_rect(pymupdf.Rect(100, 100, 400, 250))
            for value, y in (('0.5', 130), ('0.0', 170), ('-0.5', 210)):
                page.insert_text((74,y), value, fontsize=9)
            page.insert_text((160,118), 'Placebo', fontsize=9)
            page.insert_text((285,124), 'N = 35', fontsize=9)
            page.insert_text((220,268), 'Semaines', fontsize=9)
            page.insert_text((120,320), 'Conserver le texte du tableau.', fontsize=11)
            lines = self.graphic_lines(page)
            graphics = _vector_graphic_boxes(page, lines)
            self.assertEqual(len(graphics), 1)
            excluded = _automatic_figure_text(page, lines, [pymupdf.Rect(100,300,450,350)], graphics)
            excluded_text = {lines[i]['text'].strip() for i in excluded}
            self.assertTrue({'N = 35', 'Placebo'} <= excluded_text)
            self.assertNotIn('Conserver le texte du tableau.', excluded_text)

    def test_only_isolated_nearby_labels_are_eligible_for_order_exclusion(self):
        with pymupdf.open() as pdf:
            page = pdf.new_page()
            for position, text in (
                ((100,100),'Libellé court'), ((100,124),'Ne pas injecter'),
                ((100,146),'Consigne autonome.'), ((100,300),'Libellé éloigné'),
            ):
                page.insert_text(position, text)
            lines = self.graphic_lines(page)
            eligible = _ambiguous_graphic_lines(lines, [pymupdf.Rect(95,85,200,155)])
            self.assertEqual({lines[i]['text'] for i in eligible}, {'Libellé court'})
            self.assertEqual(_ambiguous_graphic_lines(lines, []), set())

    def test_figure_order_margin_is_two_centimetres_and_vertical_only(self):
        def line(text, x, y):
            return dict(text=text, block=y,
                        fragments=[dict(kind='text', text=text, locator=dict(bbox=[x,y,x+30,y+10]))])
        lines = [
            line('Libellé haut', 115, 145),
            line('Libellé bas', 115, 355),
            line('Hors largeur', 183, 270),
            line('Hors marge', 115, 358),
        ]
        region = pymupdf.Rect(100, 200, 180, 300)
        self.assertEqual(_ambiguous_graphic_lines(lines, [region]), {0, 1})

    def test_captioned_vector_region_includes_connected_diagram_below_header(self):
        with pymupdf.open() as pdf:
            page = pdf.new_page()
            page.insert_text((70,100),'Figure 1 : Organigramme')
            page.draw_rect(pymupdf.Rect(75,115,230,141))
            page.draw_rect(pymupdf.Rect(75,168,230,260))
            lines = self.graphic_lines(page)
            self.assertTrue(any(region.contains(pymupdf.Rect(75,168,230,260))
                                for region in _captioned_vector_regions(page, lines)))
    def test_source_absence_is_warning_but_lost_section_is_blocking(self):
        doc=EmaDocument(document_id='EMA-RCP-60000001',cis='60000001',source_url='local',raw_path='local',
            cis_associations=['60000001'])
        _assemble(doc,[event('4.2 Posologie et mode d’administration'),event('10 mg')],Projection())
        self.assertFalse(any(i.blocking for i in ema_structure_issues(doc,source_sections={'4.2'})))
        self.assertTrue(any(i.code=='missing_section' and i.section=='6.1' and i.blocking
            for i in ema_structure_issues(doc,source_sections={'4.2','6.1'})))
        self.assertEqual(section_heading([event('6.1'),event('Listes des excipients')],0),('6.1','Listes des excipients',2))
        self.assertEqual(source_section_numbers(dict(spans=[dict(kind='rcp',start=0,end=2)],source_lines=[
            dict(text='6.1 '),dict(text='Pour les excipients, voir rubrique 4.2.')])),{'6.1'})

    def test_order_uses_baselines_not_glyph_box_extent_and_retains_true_reversal(self):
        def fragment(y,box_y):return dict(direction=(1.,0.),writing_mode=0,chars=[dict(c='a',origin=(10,y))],locator=dict(bbox=[10,box_y,30,y+5]))
        self.assertGreater(_order_position([fragment(371,337)]),_order_position([fragment(358,347)]))
        self.assertLess(_order_position([fragment(100,90)]),_order_position([fragment(200,190)])-5)
        rotated=fragment(100,90);rotated['direction']=(.7,-.7)
        self.assertIsNone(_order_position([rotated]))
    def test_literal_typography_without_magnitude_inference(self):
        for text,wanted in [('9','⁹'),('90','⁹⁰'),(' 3 ',' ³ '),('a','^{a}')]:
            self.assertEqual(script_text(dict(text=text,script='superscript')),wanted)
        self.assertEqual(script_text(dict(text='10 mg si absence de fièvre',script='normal')),'10 mg si absence de fièvre')

    def test_sections_and_cross_page_condition_without_page_number(self):
        doc=EmaDocument(document_id='EMA-RCP-60000001',cis='60000001',source_url='local',raw_path='local',cis_associations=['60000001'])
        events=[event('4.2'),event('Posologie et mode d’administration'),
            event('Ne pas dépasser 45 mg,',page=2,block=1),
            event('administrée uniquement si la condition est remplie.',page=3,block=2)]
        result=Projection();_assemble(doc,events,result)
        self.assertEqual(doc.sections[0].number,'4.2')
        self.assertEqual(doc.sections[0].content[0].text,'Ne pas dépasser 45 mg, administrée uniquement si la condition est remplie.')

    def test_page_number_never_concatenated_into_dose_or_continuation(self):
        doc=EmaDocument(document_id='EMA-RCP-60000001',cis='60000001',source_url='local',
            raw_path='local',cis_associations=['60000001'])
        events=[event('4.2 Posologie et mode d’administration'),
                event('Ne pas dépasser 45 mg,',page=2,block=1),
                event('3',page=3,block=0) | {'page_number_candidate':True},
                event('administrée uniquement si la condition est remplie.',page=3,block=1)]
        _assemble(doc,events,Projection())
        self.assertEqual([c.text for c in doc.sections[0].content],
            ['Ne pas dépasser 45 mg,','3','administrée uniquement si la condition est remplie.'])

    def test_adverse_category_grouping_preserves_cell_notes_and_frequencies(self):
        self.assertEqual(adverse_rows([
            ['Catégorie','Fréquence','Effets indésirables'],
            ['Affections A','Fréquent','Douleur (si condition), fatigue'],
            ['Affections A','Rare','Réaction sans fièvre'],
            ['Affections B','Inconnue','Effet B']]),[
            'Affections A — Fréquent : Douleur (si condition), fatigue ; Rare : Réaction sans fièvre',
            'Affections B — Inconnue : Effet B'])
        for rows in ([['Catégorie','Fréquence','Effets indésirables'],[None,'Rare','effet']],
                     [['Catégorie','Effet'],['A','B']],
                     [['Catégorie','Fréquence','Effets indésirables'],['A','Rare','X'],['B','Rare','Y'],['A','Rare','Z']]):
            with self.assertRaises(ValueError):adverse_rows(rows)

    def test_review_sha_overlap_and_incomplete_zone(self):
        zone=TableZone(1,(0.,0.,100.,100.),'4.2','reader','source inspected')
        with self.assertRaisesRegex(ValueError,'SHA'):_validate_review(ProjectionReview(SHA,(zone,)),'b'*64)
        with self.assertRaisesRegex(ValueError,'chevauchantes'):_validate_review(ProjectionReview(SHA,(zone,zone)),SHA)
        self.assertFalse(zone.notes_complete)

    def test_section_heading_accepts_number_variants(self):
        for number, titles in (
            ('4.5', ("Interaction avec d'autres médicaments et autres formes d'interactions",
                     "Interactions avec d'autres médicaments et autres formes d'interactions")),
            ('4.3', ('Contre-indication', 'Contre-indications')),
            ('5.1', ('Propriété pharmacodynamique', 'Propriétés pharmacodynamiques')),
        ):
            for title in titles:
                with self.subTest(number=number, title=title):
                    self.assertEqual(section_heading([event(number), event(title)], 0),
                                     (number, title, 2))
        self.assertIsNone(section_heading([event('4.5'), event('mg par jour')], 0))

    def test_fragmented_heading_and_typo_preserve_source_spelling(self):
        self.assertEqual(section_heading([event('1. DÉNOMIMATION DU MÉDICAMENT')], 0),
                         ('1', 'DÉNOMIMATION DU MÉDICAMENT', 1))
        fragments = ['9.', 'DATE', 'DE', 'PREMIÈRE', 'AUTORISATION']
        events = [event(text) | {'native_bbox': [50+i*40, 100, 80+i*40, 112]}
                  for i, text in enumerate(fragments)]
        events.append(event('Date de première autorisation : 2025') |
                      {'native_bbox': [50, 127, 250, 139]})
        self.assertEqual(section_heading(events, 0), ('9', 'DATE DE PREMIÈRE AUTORISATION', 5))

    def test_section_heading_accepts_medis35_title_equivalents(self):
        for number, titles in (
            ('3', ('INFORMATIONS PHARMACEUTIQUE', 'Forme pharmaceutique')),
            ('5.2', ('Propriétés pharmacodynamiques', 'Propriétés pharmacocinétiques')),
            ('6.6', (
                "Instructions pour l'utilisation et la manipulation",
                'Instructions pour l’utilisation, la manipulation et l’élimination',
                'Précautions particulières d’élimination et de manipulation',
            )),
            ('7', ('MARKETING AUTHORISATION HOLDER', 'Titulaire de l’autorisation de mise sur le marché')),
        ):
            for title in titles:
                with self.subTest(number=number, title=title):
                    self.assertEqual(section_heading([event(number), event(title)], 0),
                                     (number, title, 2))
                    self.assertEqual(section_heading([event(f'{number}. {title}')], 0),
                                     (number, title, 1))

        self.assertIsNone(section_heading([event('8. MARKETING AUTHORISATION HOLDER')], 0))
        self.assertIsNone(section_heading([event('6.6 Instructions pour l’utilisation du dispositif')], 0))

    def test_section_heading_does_not_promote_arbitrary_numbers(self):
        self.assertIsNone(section_heading([event('10 mg par jour')],0))
        self.assertEqual(section_heading([event('4.3'),event('Contre-indications')],0),('4.3','Contre-indications',2))

    def test_png_rotation_and_bounds(self):
        with tempfile.TemporaryDirectory() as tmp,pymupdf.open() as pdf:
            page=pdf.new_page(width=200,height=300);page.insert_text((30,50),'table content')
            page.set_rotation(90)
            path,sha=_capture(page,pymupdf.Rect(230,20,280,150),Path(tmp))
            self.assertTrue(path.exists());self.assertEqual(len(sha),64)
            with self.assertRaises(ValueError):_capture(page,pymupdf.Rect(-10,0,100,100),Path(tmp))


class ProjectionTests(unittest.TestCase):
    def setUp(self):
        # Reuse the minimal local catalogue fixture, not an HTTP/source bypass.
        self.fixture=test_ema_pdf.CatalogueSourceTests();self.fixture.setUp()
        # These projection tests describe authorised medicines; withdrawal has
        # its own conservative text-only regressions.
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.fixture.path)) as db,db:
            db.execute("UPDATE bdpm_cis_raw SET authorization_status='Autorisation active'")
        self.addCleanup(self.fixture.doCleanups)
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)

    def test_no_rcp_is_not_forced(self):
        result=project_ema_pdf(self.fixture.path,self.fixture.sha,Path(self.tmp.name))
        self.assertEqual([d.cis for d in result.documents],['60000001','60000002'])
        self.assertTrue(all(s.number is None for d in result.documents for s in d.sections))
        self.assertEqual(result.manifest['publication'],'not_performed')

    def test_reviewed_zone_on_missing_page_warns_and_preserves_content(self):
        review=ProjectionReview(self.fixture.sha,(TableZone(2,(10.,10.,100.,100.),'4.2','reader','explicit',True),))
        result=project_ema_pdf(self.fixture.path,self.fixture.sha,Path(self.tmp.name),review=review)
        self.assertTrue(any(i['code']=='table_zone_invalid' and not i['blocking'] for i in result.diagnostics))
        self.assertTrue(result.documents[0].sections)

    def install_rcp(self, image_bbox=None, captioned_table=False):
        import hashlib
        import sqlite3
        from contextlib import closing
        with pymupdf.open() as pdf:
            page=pdf.new_page(width=600,height=800)
            page.insert_text((50,40),'RÉSUMÉ DES CARACTÉRISTIQUES DU PRODUIT')
            page.insert_text((50,80),'4.2 Posologie et mode d’administration')
            page.insert_text((50,110),'Ne pas dépasser 10 mg si absence de réponse.')
            for x in (50,250,450):page.draw_line((x,150),(x,230))
            for y in (150,190,230):page.draw_line((50,y),(450,y))
            for x,y,text in [(60,175,'Population'),(260,175,'Dose'),(60,215,'Adultes'),(260,215,'10 mg')]:page.insert_text((x,y),text)
            page.insert_text((50,300),'4.8 Effets indésirables')
            for x in (50,220,350,550):page.draw_line((x,340),(x,430))
            for y in (340,370,400,430):page.draw_line((50,y),(550,y))
            cells=[['Catégorie','Fréquence','Effets indésirables'],['Affections A','Rare','Douleur, fatigue'],['Affections A','Fréquent','Réaction sans fièvre']]
            for ri,row in enumerate(cells):
                for ci,text in enumerate(row):page.insert_text(((60,230,360)[ci],360+30*ri),text,fontsize=10)
            page.insert_text((50,470),'Condition après le tableau : ne pas utiliser si allergie.')
            if image_bbox:
                from tests.test_bdpm_rcp_sections import PNG
                page.insert_text((50,490),'Texte avant illustration : ne pas utiliser si allergie.')
                page.insert_image(pymupdf.Rect(image_bbox),stream=PNG)
                page.insert_text((50,590),'Texte après illustration : dose 10 mg sous condition.')
            if captioned_table:
                page=pdf.new_page(width=600,height=800)
                page.insert_text((50,50),'Tableau 2 Critères évalués')
                page.insert_text((63,65),'pendant le suivi')
                for y in (80,115,210):
                    for left, right in ((49,210),(214.5,360),(364.5,551)):
                        page.draw_line((left,y),(right,y))
                for x, texts in (
                    (55, ('Critère', 'Premier cas', 'Second cas', 'Troisième cas')),
                    (225, ('Groupe A', '7,9', '8,2', '8,4')),
                    (385, ('Groupe B', '-0,5', 'Tableau 1.', '-0,6')),
                ):
                    for y,text in zip((103,135,162,194),texts):
                        page.insert_text((x,y),text)
                page.insert_text((55,226),'a', fontsize=7)
                page.insert_text((73,227),'Participants évalués.')
                page.insert_text((55,242),'1. Note associée au tableau.')
                page.insert_text((55,282),'Paragraphe indépendant après le tableau.')
            raw=pdf.tobytes()
        self.fixture.sha=hashlib.sha256(raw).hexdigest()
        with closing(sqlite3.connect(self.fixture.path)) as db,db:
            db.execute('UPDATE bdpm_rcp_document_raw SET sha256=?,content=?',(self.fixture.sha,raw))
            db.execute('UPDATE bdpm_rcp_acquisition SET sha256=?',(self.fixture.sha,))
        return ProjectionReview(self.fixture.sha,(
            TableZone(1,(49.,149.,451.,231.),'4.2','fixture-review','Complete generated dose table',True),
            TableZone(1,(49.,339.,551.,431.),'4.8','fixture-review','Explicit generated grid, no notes',True)))

    def test_dose_and_adverse_tables_remain_png_in_their_sections(self):
        review=self.install_rcp()
        with patch.object(pymupdf.Page,'get_layout',side_effect=AssertionError('Model layout must stay disabled')):
            result=project_ema_pdf(self.fixture.path,self.fixture.sha,Path(self.tmp.name),review=review)
        sections={s.number:s for s in result.documents[0].sections}
        self.assertTrue(any(isinstance(c,TableImage) and c.image_path for c in sections['4.2'].content))
        text=' '.join(c.text for c in sections['4.8'].content if isinstance(c,Text))
        self.assertNotIn('Affections A',text)
        self.assertTrue(any(isinstance(c,TableImage) for c in sections['4.8'].content))
        self.assertIn('ne pas utiliser si allergie',text)
        self.assertTrue(any(d['code']=='adverse_fallback' and not d['blocking'] for d in result.diagnostics))
        self.assertTrue(all(c['complete'] for c in result.captures))

    def test_unreviewed_tables_use_png_without_medical_conversion(self):
        self.install_rcp()
        result=project_ema_pdf(self.fixture.path,self.fixture.sha,Path(self.tmp.name))
        self.assertTrue(any(d['code']=='table_zone_review_required' and not d['blocking'] for d in result.diagnostics))
        self.assertTrue(any(d['code']=='adverse_fallback' and not d['blocking'] for d in result.diagnostics))
        self.assertTrue(all(c['complete'] and not c['notes_reviewed'] for c in result.captures))
        self.assertEqual(len(result.captures),2)

    def test_legacy_figure_zone_cannot_remove_independent_text(self):
        self.install_rcp()
        # This fixture's instruction is deliberately designated as illustration-associated.
        review=ProjectionReview(self.fixture.sha,figures=(FigureZone(1,(45.,450.,560.,480.),'reader','fixture instruction region'),))
        result=project_ema_pdf(self.fixture.path,self.fixture.sha,Path(self.tmp.name),review=review)
        text=' '.join(c.text for s in result.documents[0].sections for c in s.content if isinstance(c,Text))
        self.assertIn('Condition après le tableau',text)
        self.assertIn('Ne pas dépasser 10 mg',text)
        self.assertTrue(any(i['code']=='figure_review_ignored' and not i['blocking'] for i in result.diagnostics))

    def test_legacy_crossing_figure_zone_is_ignored_without_removing_text(self):
        self.install_rcp()
        for bbox in ((45.,460.,100.,480.),(45.,65.,560.,90.)):
            with self.subTest(bbox=bbox):
                review=ProjectionReview(self.fixture.sha,figures=(FigureZone(1,bbox,'reader','fixture'),))
                result=project_ema_pdf(self.fixture.path,self.fixture.sha,Path(self.tmp.name),review=review)
                self.assertTrue(any(i['code']=='figure_review_ignored' and not i['blocking'] for i in result.diagnostics))
                self.assertFalse(any(i['code']=='figure_content_excluded' for i in result.diagnostics))

    def test_figure_reviews_reject_wrong_raw_and_table_overlap(self):
        review=self.install_rcp()
        figure=FigureZone(1,review.tables[0].bbox,'reader','fixture')
        with self.assertRaisesRegex(ValueError,'SHA'):
            _validate_review(ProjectionReview('b'*64,figures=(figure,)),self.fixture.sha)
        with self.assertRaises(ValueError):
            _validate_review(ProjectionReview(self.fixture.sha,review.tables,(figure,)),self.fixture.sha)

    def test_legacy_figure_label_cannot_override_generic_table_detection(self):
        review=self.install_rcp()
        # A grid deliberately designated as a graph must not be auto-captured.
        figure=FigureZone(1,review.tables[0].bbox,'reader','fixture grid designated as data graph')
        result=project_ema_pdf(self.fixture.path,self.fixture.sha,Path(self.tmp.name),
            review=ProjectionReview(self.fixture.sha,figures=(figure,)))
        self.assertEqual(len(result.captures),2)
        text=' '.join(c.text for s in result.documents[0].sections for c in s.content if isinstance(c,Text))
        self.assertIn('Ne pas dépasser 10 mg',text)
        self.assertNotIn('Adultes',text)

    def test_failed_capture_keeps_native_text_without_block_or_missing_png_reference(self):
        review=self.install_rcp()
        with patch('drug_data_sync.bdpm.rcp_ema_sections._capture',side_effect=ValueError('PNG absent')):
            result=project_ema_pdf(self.fixture.path,self.fixture.sha,Path(self.tmp.name),review=review)
        self.assertTrue(any(d['code']=='table_capture_failed' and not d['blocking'] for d in result.diagnostics))
        self.assertFalse(any(isinstance(c,TableImage) for s in result.documents[0].sections for c in s.content))
        self.assertFalse(any(d['code']=='adverse_fallback' and d['blocking'] for d in result.diagnostics))
        self.assertIn('10 mg',' '.join(c.text for s in result.documents[0].sections for c in s.content if isinstance(c,Text)))
        self.assertFalse(any(isinstance(c,Text) and 'Affections A —' in c.text
            for s in result.documents[0].sections for c in s.content))

    def test_reviewed_crop_crossing_warns_without_hiding_content(self):
        review=self.install_rcp()
        zone=review.tables[0]
        bad=ProjectionReview(review.raw_sha256,(TableZone(1,(49.,149.,451.,210.),'4.2',zone.reviewer,zone.evidence,True),review.tables[1]))
        result=project_ema_pdf(self.fixture.path,self.fixture.sha,Path(self.tmp.name),review=bad)
        self.assertTrue(any(d['code']=='table_capture_expanded' and not d['blocking'] for d in result.diagnostics))
        self.assertTrue(all(c['complete'] for c in result.captures))

    def test_invalid_table_zones_warn_without_disabling_native_detection(self):
        review=self.install_rcp()
        for bbox in ((0.,0.,900.,900.),(100.,100.,50.,50.)):
            with self.subTest(bbox=bbox):
                zone=TableZone(1,bbox,'4.2','reader','invalid crop fixture')
                result=project_ema_pdf(self.fixture.path,self.fixture.sha,Path(self.tmp.name),
                    review=ProjectionReview(review.raw_sha256,(zone,)))
                self.assertTrue(any(i['code']=='table_zone_invalid' and not i['blocking'] for i in result.diagnostics))
                self.assertEqual(len(result.captures),2)

    def test_automatic_figure_exclusion_preserves_nearby_text_and_table_pngs(self):
        self.install_rcp(image_bbox=(60,510,180,560))
        result=project_ema_pdf(self.fixture.path,self.fixture.sha,Path(self.tmp.name))
        text=' '.join(c.text for s in result.documents[0].sections for c in s.content if isinstance(c,Text))
        self.assertIn('Texte avant illustration',text);self.assertIn('Texte après illustration',text)
        self.assertEqual(len(result.captures),2)
        self.assertTrue(any(i['code']=='figure_content_excluded' and i['policy']=='native_nontext_outside_table'
                            and not i['blocking'] for i in result.diagnostics))
        self.assertFalse(any(i['code']=='unsupported_figure' for i in result.diagnostics))

    def test_raster_in_table_excludes_whole_mixed_structure(self):
        self.install_rcp(image_bbox=(70,153,100,170))
        result=project_ema_pdf(self.fixture.path,self.fixture.sha,Path(self.tmp.name))
        self.assertEqual(len(result.captures),1)
        self.assertTrue(any(i['code']=='figure_content_excluded' for i in result.diagnostics))

    def test_captioned_table_with_split_rules_is_one_png_and_consumes_cells(self):
        review = self.install_rcp(captioned_table=True)
        result = project_ema_pdf(self.fixture.path, self.fixture.sha, Path(self.tmp.name), review=review)
        captures = [c for c in result.captures if c['page'] == 2]
        self.assertEqual(len(captures), 1)
        capture = captures[0]
        lines = result.manifest['qualification']['source_lines']
        covered = {lines[i]['text'].strip() for i in capture['table_source_indices']}
        self.assertTrue({'Tableau 2 Critères évalués', 'pendant le suivi', '7,9', '-0,5',
                         'Tableau 1.', 'Participants évalués.', '1. Note associée au tableau.'} <= covered)
        self.assertTrue(capture['complete'])
        self.assertFalse(any(d['code'] == 'native_order_review' and d['page'] == 2
                             for d in result.diagnostics))
        section = next(s for s in result.documents[0].sections if s.number == '4.8')
        anchor = next(i for i, block in enumerate(section.content)
                      if isinstance(block, TableImage) and block.image_path == capture['image_path'])
        self.assertEqual(section.content[anchor+1], Text(text='Paragraphe indépendant après le tableau.'))
        self.assertFalse(any('7,9' in block.text or '-0,5' in block.text
                             for block in section.content if isinstance(block, (Text, Heading))))

        with patch('drug_data_sync.bdpm.rcp_ema_sections._capture', side_effect=OSError('capture unavailable')):
            failed = project_ema_pdf(self.fixture.path, self.fixture.sha, Path(self.tmp.name), review=review)
        self.assertFalse(any(c['page'] == 2 for c in failed.captures))
        fallback = next(s for s in failed.documents[0].sections if s.number == '4.8')
        self.assertTrue(any('7,9' in block.text for block in fallback.content if isinstance(block, Text)))

    def test_detection_failure_and_unreadable_png_keep_text_without_invalid_reference(self):
        self.install_rcp()
        with patch.object(pymupdf.Page,'find_tables',side_effect=RuntimeError('detector failure')):
            result=project_ema_pdf(self.fixture.path,self.fixture.sha,Path(self.tmp.name))
        self.assertTrue(any(i['code']=='table_detection_failed' and not i['blocking'] for i in result.diagnostics))
        self.assertEqual(len(result.captures),2)  # Geometric fallback survives SDK table failure.
        with patch.object(pymupdf.Page,'get_drawings',side_effect=RuntimeError('vector audit failure')):
            result=project_ema_pdf(self.fixture.path,self.fixture.sha,Path(self.tmp.name))
        self.assertTrue(any(i['code']=='vector_audit_failed' and not i['blocking'] for i in result.diagnostics))
        bad=Path(self.tmp.name)/'invalid.png';bad.write_bytes(b'not a PNG')
        for path in (bad,bad.parent/'absent.png'):
            with patch('drug_data_sync.bdpm.rcp_ema_sections._capture',return_value=(path,'a'*64)):
                result=project_ema_pdf(self.fixture.path,self.fixture.sha,Path(self.tmp.name))
            self.assertFalse(result.captures)
            self.assertFalse(any(isinstance(c,TableImage) for s in result.documents[0].sections for c in s.content))
        import hashlib
        from tests.test_bdpm_rcp_sections import PNG
        good=bad.parent/'header-valid.png';good.write_bytes(PNG)
        with patch('drug_data_sync.bdpm.rcp_ema_sections._capture',return_value=(good,hashlib.sha256(PNG).hexdigest())), \
                patch('drug_data_sync.bdpm.rcp_ema_sections.png_dimensions',side_effect=RuntimeError('pixels unreadable')):
            result=project_ema_pdf(self.fixture.path,self.fixture.sha,Path(self.tmp.name))
        self.assertFalse(result.captures)
        self.assertFalse(any(isinstance(c,TableImage) for s in result.documents[0].sections for c in s.content))

    def test_sdk_cell_text_is_not_extracted_or_interpreted(self):
        review=self.install_rcp()
        with patch.object(pymupdf.table.Table,'extract',side_effect=AssertionError('No EMA cell interpretation')):
            result=project_ema_pdf(self.fixture.path,self.fixture.sha,Path(self.tmp.name),review=review)
        self.assertTrue(any(d['code']=='adverse_fallback' and not d['blocking'] for d in result.diagnostics))
        section=next(s for s in result.documents[0].sections if s.number=='4.8')
        self.assertTrue(any(isinstance(c,TableImage) for c in section.content))
        self.assertFalse(any(isinstance(c,Text) and 'Affections A —' in c.text for c in section.content))


class SharedProjectionReportTests(unittest.TestCase):
    def fixture(self):
        from drug_data_sync.bdpm.rcp_sections import Section
        qualification=dict(
            acquisitions=[dict(id=1,source_url='local')],
            associations=[dict(cis=cis,acquisition_id=1) for cis in ('60000001','60000002')],
            spans=[dict(kind='notice',start=0,end=1)],
            source_lines=[dict(page=193,text='Texte patient conservé : seringue, 193')])
        documents=[EmaDocument(document_id='EMA-RCP-'+cis,cis=cis,source_url='local',raw_path='local',
            cis_associations=['60000001','60000002'],
            sections=[Section(number=None,title='Notice',content=[Text(text='Texte patient conservé : seringue, 193')])])
            for cis in ('60000001','60000002')]
        return documents,qualification

    def test_shared_cis_and_notice_report(self):
        from tests.support.medis33_report import check_shared_projection
        documents,qualification=self.fixture()
        self.assertEqual(check_shared_projection(documents,qualification,'hyrimoz'),['60000001','60000002'])

    def test_missing_cis_and_divergent_shared_content_rejected(self):
        from tests.support.medis33_report import check_shared_projection
        documents,qualification=self.fixture()
        with self.assertRaisesRegex(ValueError,'CIS projection'):
            check_shared_projection(documents[:1],qualification,'example')
        documents[1].sections[0].content[0].text='Autre contenu'
        with self.assertRaisesRegex(ValueError,'diverge'):
            check_shared_projection(documents,qualification,'example')

    def test_notice_cannot_disappear_or_p193_be_reclassified(self):
        from tests.support.medis33_report import check_shared_projection
        documents,qualification=self.fixture()
        for doc in documents:doc.sections[0].title='RCP'
        with self.assertRaisesRegex(ValueError,'Notice context missing'):
            check_shared_projection(documents,qualification,'hyrimoz')
        documents,qualification=self.fixture()
        for doc in documents:doc.sections[0].content[0].text='Texte patient omis'
        with self.assertRaisesRegex(ValueError,'literal probes'):
            check_shared_projection(documents,qualification,'hyrimoz')
        documents,qualification=self.fixture()
        qualification['spans'][0]['kind']='rcp'
        with self.assertRaisesRegex(ValueError,'page 193'):
            check_shared_projection(documents,qualification,'hyrimoz')

    def test_continuity_probe_requires_isolated_traced_page_number(self):
        from tests.support.medis33_report import tremfya_continuity
        documents,_=self.fixture();doc=documents[0]
        doc.sections[0].content=[Text(text='Dose : 45 mg,'),Text(text='3'),Text(text='administrée si condition.')]
        diagnostics=[dict(code='page_number_candidate',text='3',blocking=True)]
        self.assertEqual(tremfya_continuity(doc,diagnostics),
                         'separated_by_retained_page_number_review_required')
        with self.assertRaisesRegex(ValueError,'contaminated'):tremfya_continuity(doc,[])
        doc.sections[0].content[0].text='Dose : 45 mg, 3'
        with self.assertRaisesRegex(ValueError,'contaminated'):tremfya_continuity(doc,diagnostics)
        doc.sections[0].content=[Text(text='Dose : 45 mg, administrée si condition.')]
        self.assertEqual(tremfya_continuity(doc,[]),'contiguous')


class PageNumberPolicyTests(unittest.TestCase):
    def source(self,pages=4):
        pdf=pymupdf.open()
        lines=[]
        for number in range(1,pages+1):
            pdf.new_page(width=600,height=800)
            lines.extend([dict(page=number,native_line=0,text=str(number),bbox=[296,760,304,770]),
                          dict(page=number,native_line=1,text='Dose 10 mg si absence de fièvre',bbox=[40,80,300,92])])
        self.addCleanup(pdf.close)
        return pdf,lines

    def test_isolated_footer_does_not_require_a_matching_page_number_or_recurrence(self):
        from drug_data_sync.bdpm.rcp_ema_sections import _page_number_exclusions
        pdf, lines = self.source(1)
        lines[0].update(text='10', bbox=[520,760,528,770])
        self.assertEqual(set(_page_number_exclusions(pdf, lines)), {0})
        pdf[0].set_rotation(90)
        self.assertFalse(_page_number_exclusions(pdf, lines))

    def test_first_footer_can_shift_horizontally_like_renvela(self):
        from drug_data_sync.bdpm.rcp_ema_sections import _page_number_exclusions

        pdf, lines = self.source(3)
        lines[0]['bbox'] = [306.6, 760, 314.6, 770]
        self.assertEqual(set(_page_number_exclusions(pdf, lines)), {0, 2, 4})

    def test_footer_tolerance_and_blank_neighbours_do_not_hide_real_content(self):
        from drug_data_sync.bdpm.rcp_ema_sections import _page_number_exclusions
        pdf,lines=self.source(3)
        for line in lines[::2]:line['bbox']=[296,.94*800-.1,304,.94*800+10]
        lines.append(dict(page=2,native_line=2,text=' \u00a0 ',bbox=list(lines[2]['bbox'])))
        self.assertEqual(len(_page_number_exclusions(pdf,lines)),3)
        for text in ('mg','ne pas utiliser',''):
            lines[-1]['text']=text
            with self.subTest(text=text):self.assertEqual(set(_page_number_exclusions(pdf,lines)), {0,4})
        lines[-1]['text']=' '
        for line in lines[:6:2]:line['bbox']=[296,.90*800-.5,304,.90*800+10]
        self.assertFalse(_page_number_exclusions(pdf,lines))

    def test_medical_values_and_inline_numbers_never_approved(self):
        from drug_data_sync.bdpm.rcp_ema_sections import _page_number_exclusions
        for value in ('10 mg','Ne pas dépasser 10','3 si condition','³'):
            pdf,lines=self.source()
            for line in lines[::2]:line['text']=value
            self.assertFalse(_page_number_exclusions(pdf,lines))
        pdf,lines=self.source()
        for line in lines[::2]:line['bbox']=[296,400,304,410]
        self.assertFalse(_page_number_exclusions(pdf,lines))

    def test_recurrent_footer_can_slightly_overlap_preceding_paragraph(self):
        from drug_data_sync.bdpm.rcp_ema_sections import _page_number_exclusions
        pdf, lines = self.source(3)
        lines[3]['bbox'] = [40, 750, 520, 764]
        result = _page_number_exclusions(pdf, lines)
        self.assertEqual(set(result), {0, 2, 4})
        self.assertEqual(result[2]['policy'], 'recurrent-footer-overlap')
        self.assertEqual(result[2]['reference_source_indices'], [0, 4])

        lines[4]['bbox'] = [310, 760, 318, 770]
        self.assertNotIn(2, _page_number_exclusions(pdf, lines))
        lines[4]['bbox'] = list(lines[0]['bbox'])
        lines[3]['bbox'] = [40, 760, 520, 770]
        self.assertNotIn(2, _page_number_exclusions(pdf, lines))

    def test_exclusions_restore_literal_interpage_continuity_and_trace(self):
        fixture=test_ema_pdf.CatalogueSourceTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        from contextlib import closing
        import sqlite3,hashlib
        with pymupdf.open() as pdf:
            for number in range(1,4):
                page=pdf.new_page(width=600,height=800)
                # Footer deliberately precedes body in native extraction order.
                page.insert_text((296,775),str(number),fontsize=9)
                texts=([('4.2 Posologie et mode d’administration',80),('Ne pas dépasser 45 mg,',120)] if number==1 else
                       [('administrée uniquement si absence de fièvre.',80)] if number==2 else [('Valeur médicale isolée :',80),('3',110),('10 mg',140)])
                if number==1:page.insert_text((40,40),'RÉSUMÉ DES CARACTÉRISTIQUES DU PRODUIT')
                for text,y in texts:page.insert_text((40,y),text)
            raw=pdf.tobytes()
        sha=hashlib.sha256(raw).hexdigest()
        with closing(sqlite3.connect(fixture.path)) as db,db:
            db.execute('UPDATE bdpm_rcp_document_raw SET sha256=?,content=?',(sha,raw))
            db.execute('UPDATE bdpm_rcp_acquisition SET sha256=?',(sha,))
            db.execute("UPDATE bdpm_cis_raw SET authorization_status='Autorisation active'")
        with tempfile.TemporaryDirectory() as tmp:
            result=project_ema_pdf(fixture.path,sha,Path(tmp))
        exclusions=[d for d in result.diagnostics if d['code']=='page_number_excluded']
        self.assertEqual(len(exclusions),3)
        self.assertTrue(all(not d['blocking'] and d['raw_sha256']==sha for d in exclusions))
        source=result.manifest['qualification']['source_lines']
        for d in exclusions:
            self.assertEqual(source[d['source_index']]['text'],d['text'])
            self.assertEqual(list(source[d['source_index']]['bbox']),d['native_bbox'])
        text=' '.join(c.text for s in result.documents[0].sections for c in s.content if isinstance(c,(Text,Heading)))
        self.assertIn('45 mg, administrée uniquement si absence de fièvre.',text)
        self.assertIn('Valeur médicale isolée :',text)
        self.assertIn('3',text)
        self.assertIn('10 mg',text)
        self.assertFalse(any(d['code']=='page_number_candidate' for d in result.diagnostics))


@unittest.skipUnless(test_ema_pdf.CATALOG.exists(),'Local frozen EMA corpus unavailable')
class RealTremfyaPaginationTests(unittest.TestCase):
    def test_real_footer_exclusions_preserve_literal_dose_continuity(self):
        import json
        sha='a82fc1b88643e1e0d4d2158d8dc5abccad925778154af7049993f7cc9daab24c'
        data=json.loads(Path('tests/fixtures/rcp_validation/medis33/reviews/tremfya.json').read_text())
        review=ProjectionReview(sha,tuple(TableZone(**(z|{'bbox':tuple(z['bbox'])})) for z in data['tables']))
        with tempfile.TemporaryDirectory() as tmp:
            result=project_ema_pdf(test_ema_pdf.CATALOG,sha,Path(tmp),review=review)
        exclusions=[d for d in result.diagnostics if d['code']=='page_number_excluded']
        self.assertEqual({d['page'] for d in exclusions},set(range(1,347)))
        self.assertEqual(len(exclusions),346)
        self.assertFalse(any(d['code']=='page_number_candidate' for d in result.diagnostics))
        source=result.manifest['qualification']['source_lines']
        for d in exclusions:
            line=source[d['source_index']]
            self.assertEqual(line['text'].strip(),str(d['page']))
            self.assertEqual(list(line['bbox']),d['native_bbox'])
            self.assertFalse(d['blocking'])
        for doc in result.documents:
            text=' '.join(c.text for s in doc.sections for c in s.content if isinstance(c,(Text,Heading)))
            self.assertIn('45 mg, administrée',text)
            self.assertNotIn('45 mg, 3',text)
            self.assertIn('0,45 mL',text)
            self.assertIn('100 mg',text)
            self.assertTrue(any(s.title=='Notice' for s in doc.sections))

    def test_real_tevagrastim_and_ytracis_footer_regressions(self):
        from drug_data_sync.bdpm.rcp_ema_qualification import qualify_catalog
        from drug_data_sync.bdpm.rcp_ema_source import read_ema_source
        from drug_data_sync.bdpm.rcp_ema_sections import _page_number_exclusions
        cases=[('03dbdc72c76be3e7e7bffb4e8f78c8d98c26a59244b4bf7469e80ae27e9302bd',70),
               ('8123b33241b10dbfcb4629bb3467aa1429670b294228dd092db39f98319cf5ff',19)]
        for sha,count in cases:
            with self.subTest(sha=sha):
                q=qualify_catalog(test_ema_pdf.CATALOG,sha)
                raw,_=read_ema_source(test_ema_pdf.CATALOG,sha)
                with pymupdf.open(stream=raw,filetype='pdf') as pdf:
                    approved=_page_number_exclusions(pdf,q['source_lines'])
                self.assertEqual(len(approved),count)
                self.assertEqual({v['page'] for v in approved.values()},set(range(1,count+1)))
                for index,trace in approved.items():
                    self.assertEqual(q['source_lines'][index]['text'].strip(),str(trace['page']))
