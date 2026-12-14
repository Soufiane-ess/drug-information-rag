import unittest
from drug_data_sync.bdpm.rcp_ema_qualification import SourceLine, segment, EmaDocument
from drug_data_sync.bdpm.rcp_sections import Document

SHA='a'*64

def lines(*texts):
    return [SourceLine(1, i, t) for i,t in enumerate(texts)]

class QualificationTests(unittest.TestCase):
    def test_midpage_notice_and_unqualified_prefix_are_preserved(self):
        source=lines('preface','RÉSUMÉ DES CARACTÉRISTIQUES DU PRODUIT','body',
                     'NOTICE : INFORMATION DE L’UTILISATEUR','1. Dénomination du médicament',
                     'Composition qualitative et quantitative','Forme pharmaceutique')
        units=segment(source,SHA)
        self.assertEqual([u.kind for u in units],['undetermined','rcp','notice'])
        self.assertEqual([i for u in units for i in range(u.start,u.end)],list(range(len(source))))
        self.assertTrue(all(u.fidelity=='not_evaluated' for u in units))

    def test_multiple_rcps_and_unordered_annexes(self):
        source=lines('NOTICE','patient','ANNEXE II','RÉSUMÉ DES CARACTÉRISTIQUES DU PRODUIT',
            '1. Dénomination du médicament','Produit A','2. Composition qualitative et quantitative',
            '3. Forme pharmaceutique','1. Dénomination du médicament','Produit B',
            '2. Composition qualitative et quantitative','3. Forme pharmaceutique')
        units=segment(source,SHA)
        self.assertEqual([u.kind for u in units],['notice','annex','rcp'])
        self.assertTrue(all(not hasattr(span,'unit_id') for span in units))

    def test_external_annex_reference_preserves_rcp_until_actual_annex(self):
        source = lines('RÉSUMÉ DES CARACTÉRISTIQUES DU PRODUIT', 'Annexe V.',
                       '7. Titulaire', 'ANNEXE II', 'Contenu annexe')
        units = segment(source, SHA, external_annex_references=frozenset({1}))
        self.assertEqual([(u.kind, u.start, u.end) for u in units],
                         [('rcp', 0, 3), ('annex', 3, 5)])

    def test_wrapped_annex_and_notice_references_keep_the_rcp_context(self):
        for reference in ('notice.', 'Annexe.', 'Annexe 2.', 'Annexe V.'):
            with self.subTest(reference=reference):
                source = [
                    SourceLine(1, 0, 'RÉSUMÉ DES CARACTÉRISTIQUES DU PRODUIT'),
                    SourceLine(1, 1, 'Pour les instructions, voir', (50, 100, 240, 112)),
                    SourceLine(1, 2, reference, (50, 112, 110, 124)),
                    SourceLine(2, 0, 'ANNEXE 2', (50, 100, 140, 112)),
                ]
                units = segment(source, SHA)
                self.assertEqual([(u.kind, u.start) for u in units], [('rcp', 0), ('annex', 3)])

    def test_unknown_not_forced_and_bad_positions_rejected(self):
        self.assertEqual(segment(lines('Numéro AMM UE','Présentation'),SHA)[0].kind,'undetermined')
        with self.assertRaisesRegex(ValueError,'positions'):
            segment([SourceLine(1,0,'a'),SourceLine(1,0,'b')],SHA)

    def test_wrapped_rcp_heading(self):
        self.assertEqual(segment(lines('RÉSUMÉ DES CARACTÉRISTIQUES','DU PRODUIT','body'),SHA)[0].kind,'rcp')

    def test_ema_metadata_does_not_relax_bdpm_contract(self):
        doc=EmaDocument(document_id='EMA-RCP-60000001',cis='60000001',source_url='https://ema.europa.eu/test',
            raw_path='sqlite:///catalog#sha256='+SHA,cis_associations=['60000001','60000002'],
            status_assertions=[dict(cis='60000001',source='BDPM',context='authorization_status',
                                    value='Retirée',snapshot_id='s')])
        self.assertEqual(doc.status_assertions[0].value,'Retirée')
        with self.assertRaises(ValueError):Document.model_validate(doc.model_dump())

    def test_page_number_is_not_rcp_heading(self):
        units=segment(lines('1','ANNEXE I','RÉSUMÉ DES CARACTÉRISTIQUES DU PRODUIT','body'),SHA)
        self.assertEqual([u.kind for u in units],['undetermined','annex','rcp'])

    def test_patient_notice_variants(self):
        for title in ('B. NOTICE','Notice : Information du patient'):
            with self.subTest(title=title):
                self.assertEqual(segment(lines(title,'body'),SHA)[0].kind,'notice')


# Optional local evidence; portable synthetic tests above always run.
from pathlib import Path
from importlib.util import find_spec
import hashlib
import json
from drug_data_sync.bdpm.rcp_ema_qualification import qualify_catalog

CATALOG=Path('ingested_data/medis22/full/catalog.sqlite')

@unittest.skipUnless(CATALOG.exists() and find_spec('pymupdf'), 'Local frozen EMA corpus unavailable')
class RealQualificationTests(unittest.TestCase):
    def test_eight_raws_partition_provenance_and_known_boundaries(self):
        with CATALOG.open('rb') as handle:
            before=hashlib.file_digest(handle,'sha256').hexdigest()
        sample=json.loads(Path('tests/fixtures/rcp_validation/medis29/sample.json').read_text())['documents']
        for record in sample:
            with self.subTest(document=record['name']):
                result=qualify_catalog(CATALOG,record['raw_sha256'])
                units=result['spans'];source=result['source_lines']
                self.assertEqual(result['pages'],record['pages'])
                self.assertEqual([i for u in units for i in range(u['start'],u['end'])],list(range(len(source))))
                self.assertTrue(result['associations'])
                self.assertFalse(any(i['blocking'] for i in result['diagnostics']))
                if record['name']=='hyrimoz':
                    kinds={u['kind'] for u in units if any(l['page']==193 for l in source[u['start']:u['end']])}
                    self.assertEqual(kinds,{'notice'})
                    self.assertTrue(any(u['kind']=='rcp' for u in units))
                if record['name']=='mimpara':self.assertFalse(any(u['kind']=='rcp' for u in units))
                if record['name']=='ytracis':
                    self.assertTrue(any('retir' in str(s).lower() or 'abrog' in str(s).lower() for s in result['source_statuses']))
        with CATALOG.open('rb') as handle:
            self.assertEqual(hashlib.file_digest(handle,'sha256').hexdigest(),before)
