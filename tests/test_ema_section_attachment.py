"""Section ownership is frozen before destructive projection operations."""
from pathlib import Path
import unittest
from unittest.mock import patch

import pymupdf

from drug_data_sync.bdpm.rcp_ema_sections import (
    ProjectionReview, TableZone, project_ema_pdf, _preidentified_sections,
    Projection, _assemble, _section_recoveries,
)
from drug_data_sync.bdpm.rcp_sections import TableImage, Text
from drug_data_sync.bdpm.rcp_ema_qualification import EmaDocument
from tests import test_ema_sections


class SectionAttachmentTests(unittest.TestCase):
    def setUp(self):
        self.case=test_ema_sections.ProjectionTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.review=self.case.install_rcp()

    def project(self, review=None):
        return project_ema_pdf(self.case.fixture.path,self.case.fixture.sha,
                               Path(self.case.tmp.name),review=review)

    def assert_adverse_png(self,result):
        sections={s.number:s for s in result.documents[0].sections}
        self.assertTrue(any(isinstance(c,TableImage) for c in sections['4.8'].content))
        self.assertIn('Condition après le tableau', ' '.join(
            c.text for c in sections['4.8'].content if isinstance(c,Text)))
        self.assertFalse(any(d['code']=='table_consumes_section_boundary' for d in result.diagnostics))
        self.assertFalse(any(d['blocking'] and d['code']=='duplicate_section' for d in result.diagnostics))
        return sections

    def test_png_including_heading_keeps_source_section_and_text(self):
        zone=TableZone(1,(49.,280.,551.,431.),'4.8','fixture','Includes source heading',True)
        result=self.project(ProjectionReview(self.case.fixture.sha,(self.review.tables[0],zone)))
        self.assert_adverse_png(result)
        capture=next(c for c in result.captures if c['bbox'][1]<300<c['bbox'][3])
        lines=result.manifest['qualification']['source_lines']
        self.assertTrue(any(lines[i]['text'].startswith('4.8') for i in capture['source_indices']))

    def test_heading_survives_figure_annotation_exclusion(self):
        def exclude_heading(page,lines,*args):
            return {i:'illustration_reference_list' for i,l in enumerate(lines)
                    if l['text'].startswith('4.8')}
        with patch('drug_data_sync.bdpm.rcp_ema_sections._automatic_figure_text',side_effect=exclude_heading):
            result=self.project(self.review)
        self.assert_adverse_png(result)
        self.assertTrue(any(d['code']=='figure_content_excluded' for d in result.diagnostics))

    def test_formula_including_heading_uses_same_source_attachment(self):
        prefix='drug_data_sync.bdpm.rcp_ema_sections.'
        with (patch.object(pymupdf.Page,'find_tables',return_value=type('Finder',(),{'tables':[]})()),
              patch(prefix+'_ruled_table_boxes',return_value=[]),
              patch(prefix+'_column_table_boxes',return_value=[]),
              patch(prefix+'_formula_boxes',return_value=[pymupdf.Rect(49,280,551,431)])):
            result=self.project()
        self.assert_adverse_png(result)
        self.assertTrue(any(d['code']=='formula_png' for d in result.diagnostics))

    def test_capture_failure_keeps_preidentified_section_and_native_text(self):
        zone=TableZone(1,(49.,280.,551.,431.),'4.8','fixture','Includes source heading',True)
        with patch('drug_data_sync.bdpm.rcp_ema_sections._capture',side_effect=OSError('capture unavailable')):
            result=self.project(ProjectionReview(self.case.fixture.sha,(zone,)))
        section=next(s for s in result.documents[0].sections if s.number=='4.8')
        self.assertFalse(any(isinstance(c,TableImage) for c in section.content))
        self.assertIn('Douleur, fatigue',' '.join(c.text for c in section.content if isinstance(c,Text)))
        self.assertTrue(any(d['code']=='table_capture_failed' and not d['blocking'] for d in result.diagnostics))

    def test_capture_spanning_two_headings_preserves_both_sections(self):
        zone=TableZone(1,(49.,60.,551.,431.),'4.2','fixture','Both source headings',True)
        result=self.project(ProjectionReview(self.case.fixture.sha,(zone,)))
        sections={s.number:s for s in result.documents[0].sections}
        self.assertIn('4.8',sections)
        self.assertTrue(any(isinstance(c,TableImage) for c in sections['4.2'].content))
        self.assertIn('Condition après le tableau',' '.join(c.text for c in sections['4.8'].content if isinstance(c,Text)))
        self.assertFalse(any(d['code']=='table_consumes_section_boundary' for d in result.diagnostics))


class HeadingIdentificationTests(unittest.TestCase):
    @staticmethod
    def line(text,owner=0,kind='rcp'):
        return dict(kind='line',text=text,page=1,owner=owner,span_kind=kind)

    def test_split_heading_skips_blank_lines_and_keeps_repeated_occurrences(self):
        lines=[self.line('4.8'),self.line(' '),self.line('Effets indésirables'),
               self.line('4.8 Effets indésirables')]
        markers,members=_preidentified_sections(lines)
        self.assertEqual(list(markers),[0,3])
        self.assertEqual(members,{0,2,3})
        self.assertEqual(markers[0]['section_heading'],('4.8','Effets indésirables'))

    def test_no_heading_across_documentary_boundary_or_inside_notice(self):
        lines=[self.line('4.8'),self.line('Effets indésirables',owner=1),
               self.line('4.8 Effets indésirables',owner=2,kind='notice'),self.line('10 mg')]
        self.assertEqual(_preidentified_sections(lines),({},set()))

    def test_assembly_does_not_recognize_new_headings_after_projection(self):
        document=EmaDocument(document_id='EMA-RCP-60000001',cis='60000001',
            raw_path='sqlite:///catalog.sqlite#sha256='+('a'*64),
            source_url='https://www.ema.europa.eu/example.pdf',cis_associations=['60000001'])
        events=[dict(self.line('4.8'),block=0),dict(self.line('Effets indésirables'),block=1)]
        _assemble(document,events,Projection(),headings_preidentified=True)
        self.assertEqual([s.number for s in document.sections],[None])

    def test_long_candidate_preserves_body_on_both_sides_of_title(self):
        body = 'Les données disponibles pour cette population sont limitées. ' * 3
        texts = [
            '5.1 Propriétés pharmacodynamiques', '5.2. '+body,
            'Fin du paragraphe.Propriétés pharmacocinétiques Absorption et biodisponibilité',
            '5.3 Données de sécurité préclinique',
        ]
        lines = [dict(self.line(text), block=index) for index,text in enumerate(texts)]
        recovered, stripped = _section_recoveries(lines)
        document = EmaDocument(document_id='EMA-RCP-60000001',cis='60000001',
            raw_path='sqlite:///catalog.sqlite#sha256='+('a'*64),
            source_url='https://www.ema.europa.eu/example.pdf',cis_associations=['60000001'])
        events = [
            dict(lines[0], kind='section', section_heading=('5.1', 'Propriétés pharmacodynamiques')),
            dict(lines[1], text=stripped[1]),
            dict(lines[2], **recovered[2]) | {'kind': 'section'},
        ]
        result = Projection()
        _assemble(document, events, result, headings_preidentified=True)
        previous, current = document.sections
        self.assertEqual([item.text for item in previous.content], [body.strip(), 'Fin du paragraphe.'])
        self.assertEqual((current.number, current.title), ('5.2', 'Propriétés pharmacocinétiques'))
        self.assertEqual([item.text for item in current.content], ['Absorption et biodisponibilité'])
        self.assertEqual(result.diagnostics[0]['code'], 'section_title_relocated')
        self.assertFalse(result.diagnostics[0]['blocking'])

    def test_isolated_number_with_missing_title_at_different_levels(self):
        for before, marker, after, expected in (
            ('4 Données cliniques', '4.1', '4.2 Posologie et mode d’administration', 'Indications thérapeutiques'),
            ('7 Titulaire de l’autorisation', '8.', '9 Date de première autorisation',
             'Numéro(s) d’autorisation de mise sur le marché'),
        ):
            with self.subTest(marker=marker):
                recovered, stripped = _section_recoveries([
                    self.line(before), self.line(marker), self.line('Contenu conservé.'), self.line(after),
                ])
                self.assertEqual(recovered[1]['section_heading'], (marker.rstrip('.'), expected))
                self.assertEqual(recovered[1]['recovery_code'], 'section_title_supplied')
                self.assertEqual(stripped, {})

    def test_misnumbered_title_in_later_sequence(self):
        lines = [
            self.line('1 Dénomination du médicament', owner=1),
            self.line('6.5 Nature et contenu de l’emballage extérieur', owner=1),
            self.line('6.6 Précautions particulières d’élimination et manipulation', owner=1),
            self.line('1 Dénomination du médicament', owner=1),
            self.line('6.4 Précautions particulières de conservation', owner=1),
            self.line('6.6', owner=1), self.line('Nature et contenu de l’emballage extérieur', owner=1),
            self.line('Contenu de la rubrique.', owner=1),
            dict(self.line('6.6 Précautions particulières d’élimination et manipulation', owner=1), page=2),
        ]
        recovered, stripped = _section_recoveries(lines)
        self.assertEqual(recovered[6]['section_heading'], ('6.5', 'Nature et contenu de l’emballage extérieur'))
        self.assertEqual(recovered[6]['source_number'], '6.6')
        self.assertEqual(stripped, {5: ''})

    def test_ambiguous_or_unconfirmed_candidates_stay_unresolved(self):
        heading = '6.6 Nature et contenu de l’emballage extérieur'
        before = self.line('6.4 Précautions particulières de conservation')
        after = self.line('6.6 Précautions particulières d’élimination et manipulation')
        for lines in (
            [before, self.line(heading), self.line(heading), after],
            [before, self.line(heading), dict(after, owner=1)],
            [before, dict(self.line('6.5'), native_bbox=[50, 80, 60, 90]),
             dict(self.line('Un autre intitulé'), native_bbox=[80, 80, 250, 90]), after],
            [self.line('5.1 Propriétés pharmacodynamiques'),
             self.line('5.2 Voir les Propriétés pharmacocinétiques pour les détails. '*4),
             self.line('5.3 Données de sécurité préclinique')],
            [self.line('5.1 Propriétés pharmacodynamiques'), self.line('5.2 Quelques mots.'),
             self.line('Propriétés pharmacocinétiques'), self.line('5.3 Données de sécurité préclinique')],
        ):
            with self.subTest(lines=lines):
                self.assertEqual(_section_recoveries(lines), ({}, {}))
