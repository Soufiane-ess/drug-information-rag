from contextlib import nullcontext
from pathlib import Path
import unittest
from unittest.mock import patch

from tests.support.medis35_scope_report import categories, previous_control_lines


class ScopeAttributionTests(unittest.TestCase):
    def fixture(self):
        texts=['Medical paragraph','Table cell','Earlier medical text','Figure caption']
        fragments=[dict(kind='text',text=text,block_index=i,line_index=0,direction=(1.,0.),
            chars=[dict(c='a',origin=(20,y))],locator=dict(bbox=[20,y-10,100,y+5]))
            for i,(text,y) in enumerate(zip(texts,[200,100,150,10]))]
        old=dict(manifest=dict(qualification=dict(raw_sha256='a'*64,
            source_lines=[dict(text=t) for t in texts],spans=[dict(start=0,end=4)])),
            diagnostics=[dict(code='native_order_review',source_index=2),dict(code='figure_content_excluded',source_index=3)],
            captures=[dict(page=1,bbox=[10,85,110,120])])
        return old,[dict(page=1,fragments=fragments)]

    def test_historical_predecessor_skips_png_cells_and_explicit_exclusions(self):
        old,views=self.fixture()
        with patch('tests.support.medis35_scope_report.open_ema_pdf',return_value=nullcontext(views)):
            self.assertEqual(previous_control_lines(old,Path('local')),{2:0})

    def test_unreproducible_historical_blocker_is_not_given_an_invented_reason(self):
        old,views=self.fixture();views[0]['fragments'][2]['chars'][0]['origin']=(20,250)
        with patch('tests.support.medis35_scope_report.open_ema_pdf',return_value=nullcontext(views)):
            with self.assertRaisesRegex(ValueError,'Cannot reproduce'):previous_control_lines(old,Path('local'))

    def test_scope_categories_follow_verified_capture_and_diagnostic_indices(self):
        artifact=dict(captures=[dict(source_indices=[1,2])],diagnostics=[
            dict(code='figure_content_excluded',source_index=3),dict(code='administrative_content',source_index=4),
            dict(code='table_text_fallback',source_index=5),dict(code='native_order_review',source_index=6)])
        self.assertEqual(categories(artifact),{1:'table',2:'table',3:'figure',4:'administrative',5:'table_fallback'})
