"""MEDIS-32 native-reader regression tests; never certify medical fidelity."""
import hashlib
from contextlib import closing
from pathlib import Path
import unittest
from unittest.mock import patch

import pymupdf

from drug_data_sync.bdpm.rcp_ema_pdf import (
    open_ema_pdf, page_view, locator, PdfReadError, PdfGlyphInventoryError,
    reviewed_empty_p, validate_glyph_inventory, _REVIEWED_EMPTY_P_RAW,
    _APPROVED_EMPTY_P_POSITIONS,
)

SHA='a'*64
MODULE='drug_data_sync.bdpm.rcp_ema_pdf'


def glyph():
    return dict(font='ZWAdobeF',bbox=[1,2,1,3],chars=[dict(c='P',bbox=[1,2,1,3])])


def pdf_bytes(rotation=0):
    with pymupdf.open() as pdf:
        page=pdf.new_page(width=300,height=200)
        page.insert_text((40,50),'10',fontsize=12)
        page.insert_text((54,45),'9',fontsize=7)
        page.insert_text((60,50),'/L',fontsize=12)
        page.set_rotation(rotation)
        return pdf.tobytes()


class GlyphTests(unittest.TestCase):
    def test_exact_policy_and_other_raw_never_filtered(self):
        self.assertEqual(len(_APPROVED_EMPTY_P_POSITIONS),66)
        for page,index in _APPROVED_EMPTY_P_POSITIONS:
            self.assertTrue(reviewed_empty_p(_REVIEWED_EMPTY_P_RAW,glyph(),page,index))
        self.assertFalse(reviewed_empty_p(SHA,glyph(),2,12))

    def test_new_position_and_changed_properties_rejected(self):
        with self.assertRaises(PdfGlyphInventoryError):
            reviewed_empty_p(_REVIEWED_EMPTY_P_RAW,glyph(),1,0)
        for field,value in [('font','Other'),('bbox',[1,2,2,3]),('chars',[dict(c='Q',bbox=[1,2,1,3])]),
                            ('chars',[dict(c='P',bbox=[1,2,2,3])])]:
            span=glyph();span[field]=value
            with self.subTest(field=field,value=value),self.assertRaises(PdfGlyphInventoryError):
                reviewed_empty_p(_REVIEWED_EMPTY_P_RAW,span,2,12)

    def test_missing_extra_duplicate_inventory_rejected(self):
        positions=list(_APPROVED_EMPTY_P_POSITIONS)
        validate_glyph_inventory(_REVIEWED_EMPTY_P_RAW,list(range(1,20)),positions)
        for bad in (positions[:-1],positions+[(1,0)],positions+[positions[0]]):
            with self.assertRaises(PdfGlyphInventoryError):
                validate_glyph_inventory(_REVIEWED_EMPTY_P_RAW,list(range(1,20)),bad)


class ReaderTests(unittest.TestCase):
    def test_real_pdf_rotation_coordinates_and_native_character_preservation(self):
        # Actual encoded/reopened PDF bytes, not mocked page geometry.
        for rotation in (0,90,180,270):
            with self.subTest(rotation=rotation),pymupdf.open(stream=pdf_bytes(rotation),filetype='pdf') as pdf:
                view=page_view(pdf[0],SHA)
                self.assertEqual(view['rotation'],rotation)
                native=pdf[0].get_text('rawdict',sort=False)
                expected_text=''.join(c['c'] for b in native['blocks'] if b['type']==0 for l in b['lines'] for s in l['spans'] for c in s['chars'])
                self.assertEqual(''.join(f['text'] for f in view['fragments']),expected_text)
                self.assertTrue(any(f['script']=='superscript' for f in view['fragments']))
                self.assertEqual([f['locator']['fragment_index'] for f in view['fragments']],list(range(len(view['fragments']))))
                for f in view['fragments']:
                    loc=f['locator'];x0,y0,x1,y1=loc['native_bbox']
                    expected={0:[x0,y0,x1,y1],90:[200-y1,x0,200-y0,x1],
                              180:[300-x1,200-y1,300-x0,200-y0],
                              270:[y0,300-x1,y1,300-x0]}[rotation]
                    for actual,wanted in zip(loc['bbox'],expected):
                        self.assertAlmostEqual(actual,wanted,places=4)
                    self.assertEqual(f['text'],''.join(c['c'] for c in f['chars']))
                    self.assertIn('origin',f['chars'][0])

    def test_offpage_geometry_never_clipped(self):
        with pymupdf.open(stream=pdf_bytes(),filetype='pdf') as pdf:
            loc=locator(pdf[0],SHA,[-10,20,20,30])
            self.assertIsNone(loc['bbox'])
            self.assertEqual(loc['native_bbox'],[-10,20,20,30])
            self.assertIn('not clipped',loc['bbox_unavailable_reason'])

    def source(self,raw):
        return patch(MODULE+'.read_ema_source',return_value=(raw,dict(acquisitions=[{'source_url':'https://ema.europa.eu/test'}],associations=[{'cis':'60000001'}],source_statuses=[])))

    def test_success_partial_failure_and_one_shot(self):
        with self.source(pdf_bytes()),open_ema_pdf(Path('unused'),SHA) as reader:
            list(reader)
            with self.assertRaises(PdfReadError):list(reader)
        self.assertEqual(reader.manifest['status'],'technical_success')
        self.assertEqual(reader.manifest['medical_fidelity'],'not_evaluated')
        self.assertEqual(len(reader.manifest['code_sha256']),64)
        with self.source(pdf_bytes()),open_ema_pdf(Path('unused'),SHA) as partial:
            pass
        self.assertEqual(partial.manifest['status'],'incomplete')
        with self.source(b'broken'),self.assertRaises(PdfReadError) as raised:
            with open_ema_pdf(Path('unused'),SHA):pass
        self.assertEqual(raised.exception.manifest['status'],'technical_failure')

    def test_warning_is_distinct_from_failure(self):
        with self.source(pdf_bytes()),patch(MODULE+'.pymupdf.TOOLS.mupdf_warnings',side_effect=['','engine warning','']),open_ema_pdf(Path('unused'),SHA) as reader:
            list(reader)
        self.assertEqual(reader.manifest['status'],'warning')
        self.assertEqual(reader.manifest['diagnostics'][0]['code'],'engine_warning')

    def test_catalog_integrity_error_is_not_bypassed(self):
        with patch(MODULE+'.read_ema_source',side_effect=ValueError('SHA mismatch')),self.assertRaisesRegex(PdfReadError,'SHA mismatch'):
            with open_ema_pdf(Path('unused'),SHA):pass

    def test_inventory_preflight_fails_before_yielding_reader(self):
        with self.source(pdf_bytes()),self.assertRaises(PdfGlyphInventoryError):
            with open_ema_pdf(Path('unused'),_REVIEWED_EMPTY_P_RAW):
                self.fail('No reader may escape a mismatched inventory')


CATALOG=Path('ingested_data/medis22/full/catalog.sqlite')

@unittest.skipUnless(CATALOG.exists(),'Local frozen EMA corpus unavailable')
class RealEmaTests(unittest.TestCase):
    def test_eight_ema_pdfs_complete_inventory_and_native_scripts(self):
        import json
        sample=json.loads(Path('tests/fixtures/rcp_validation/medis29/sample.json').read_text())['documents']
        reference={r['name']:r for r in json.loads(
            Path('tests/fixtures/rcp_validation/medis32/results.json').read_text())['documents']}
        def catalogue_hash():
            with CATALOG.open('rb') as stream:
                return hashlib.file_digest(stream,'sha256').hexdigest()
        before=catalogue_hash()
        for record in sample:
            with self.subTest(document=record['name']):
                count=0;superscripts=0;characters=0;images=0
                with open_ema_pdf(CATALOG,record['raw_sha256']) as reader:
                    for view in reader:
                        count+=1
                        indices=[f['locator']['fragment_index'] for f in view['fragments']]
                        self.assertEqual(indices,sorted(set(indices)))
                        self.assertEqual(len(indices)+len(view['excluded_glyphs']),view['native_fragment_count'])
                        for fragment in view['fragments']:
                            self.assertEqual(fragment['locator']['page'],count)
                            if fragment['kind']=='text':
                                self.assertEqual(fragment['text'],''.join(c['c'] for c in fragment['chars']))
                                superscripts+=fragment['script']=='superscript'
                                characters+=len(fragment['text'])
                            elif fragment['kind']=='image':
                                images+=1
                                self.assertEqual(len(fragment['image_sha256']),64)
                self.assertTrue(reader.manifest['completed'])
                self.assertEqual(count,record['pages'])
                excluded=reader.manifest['excluded_glyphs']
                if record['name']=='ytracis':
                    self.assertTrue(reader.manifest['approved_inventory_verified'])
                    self.assertEqual({(e['page'],e['fragment_index']) for e in excluded},_APPROVED_EMPTY_P_POSITIONS)
                    self.assertEqual(len(excluded),66)
                else:self.assertFalse(excluded)
                if record['name'] in ('tevagrastim','trisenox'):self.assertGreater(superscripts,0)
                expected=reference[record['name']]
                for key,actual in dict(pages=count,characters=characters,
                        superscript_spans=superscripts,images=images,excluded=len(excluded),
                        status=reader.manifest['status'],
                        diagnostics=len(reader.manifest['diagnostics'])).items():
                    self.assertEqual(actual,expected[key],key)
                self.assertEqual(reader.manifest['medical_fidelity'],'not_evaluated')
        self.assertEqual(catalogue_hash(),before,'Frozen catalogue changed during read')


class NativeBlockTests(unittest.TestCase):
    def test_images_zero_width_other_glyphs_and_indices_preserved(self):
        # The SDK dictionary is controlled here to cover invisible fragments
        # that are deliberately not authorised for exclusion on another RAW.
        span=glyph() | dict(size=10,flags=0)
        span['chars'][0]['origin']=[1,2]
        line=dict(dir=[1,0],wmode=0,spans=[span])
        data=dict(blocks=[dict(type=0,lines=[line]),
                         dict(type=1,bbox=[10,10,20,20],image=b'original-image',width=10,height=10),
                         dict(type=0,lines=[line]),dict(type=42,bbox=[20,20,30,30])])
        with pymupdf.open(stream=pdf_bytes(),filetype='pdf') as pdf:
            page=pdf[0]
            with patch.object(page,'get_text',return_value=data):view=page_view(page,SHA)
        self.assertEqual([f['locator']['fragment_index'] for f in view['fragments']],[0,1,2,3])
        self.assertEqual([f['kind'] for f in view['fragments']],['text','image','text','unsupported'])
        self.assertEqual(view['fragments'][0]['text'],'P')
        self.assertEqual(view['fragments'][1]['image_sha256'],hashlib.sha256(b'original-image').hexdigest())
        self.assertFalse(view['excluded_glyphs'])


class CatalogueSourceTests(unittest.TestCase):
    def setUp(self):
        import sqlite3
        import tempfile
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'catalog.sqlite'
        raw=pdf_bytes();self.sha=hashlib.sha256(raw).hexdigest()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript('''
                CREATE TABLE bdpm_rcp_document_raw(sha256 TEXT,content BLOB);
                CREATE TABLE bdpm_rcp_acquisition(id INTEGER,snapshot_id TEXT,source_url TEXT,sha256 TEXT);
                CREATE TABLE bdpm_rcp_association(acquisition_id INTEGER,cis TEXT,source TEXT);
                CREATE TABLE bdpm_cis_raw(cis TEXT,snapshot_id TEXT,authorization_status TEXT,
                    commercialization_status TEXT,availability_status TEXT);
            ''')
            db.execute('INSERT INTO bdpm_rcp_document_raw VALUES (?,?)',(self.sha,raw))
            db.execute('INSERT INTO bdpm_rcp_acquisition VALUES (1,?,?,?)',('s','https://ema.europa.eu/test',self.sha))
            db.executemany('INSERT INTO bdpm_rcp_association VALUES (1,?,?)',[('60000001','EMA'),('60000002','EMA')])
            db.execute('INSERT INTO bdpm_cis_raw VALUES (?,?,?,?,?)',('60000001','s','Retirée',None,None))

    def test_real_catalogue_hash_provenance_and_read_only(self):
        before=self.path.read_bytes()
        with open_ema_pdf(self.path,self.sha) as reader:list(reader)
        self.assertEqual(self.path.read_bytes(),before)
        self.assertEqual(len(reader.manifest['associations']),2)
        self.assertEqual(reader.manifest['source_statuses'][0]['authorization_status'],'Retirée')

    def test_corrupted_raw_rejected_before_pdf_open(self):
        import sqlite3
        with closing(sqlite3.connect(self.path)) as db, db:db.execute('UPDATE bdpm_rcp_document_raw SET content=?',(b'altered',))
        with patch(MODULE+'.pymupdf.open') as opened,self.assertRaisesRegex(PdfReadError,'hash mismatch'):
            with open_ema_pdf(self.path,self.sha):pass
        opened.assert_not_called()

    def test_missing_provenance_rejected_before_pdf_open(self):
        import sqlite3
        with closing(sqlite3.connect(self.path)) as db, db:db.execute('DELETE FROM bdpm_rcp_association')
        with patch(MODULE+'.pymupdf.open') as opened,self.assertRaisesRegex(PdfReadError,'provenance'):
            with open_ema_pdf(self.path,self.sha):pass
        opened.assert_not_called()
