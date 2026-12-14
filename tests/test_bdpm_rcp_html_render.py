"""Opt-in Chromium regressions: MEDIS28_BROWSER_TESTS=1 with installed browser."""
import hashlib
from unittest.mock import patch
import os
import unittest
from playwright.async_api import BrowserType, Browser, BrowserContext, Page

from drug_data_sync.bdpm.rcp_html_render import TableLocation, Capture, capture_table, capture_tables, png_dimensions


@unittest.skipUnless(os.environ.get('MEDIS28_BROWSER_TESTS')=='1','Requires explicitly installed Playwright Chromium')
class BrowserCaptureTests(unittest.TestCase):
    def render(self,body):
        raw=('<html><head><style>table{border-collapse:collapse}td{border:1px solid black;padding:4px}</style></head>'
             '<body><main><div id="tabpanel-rcp-panel">'+body+'</div></main></body></html>').encode()
        locator=TableLocation(raw_sha256=hashlib.sha256(raw).hexdigest(),panel_id='tabpanel-rcp-panel',
            node_path=[0])
        return capture_table(raw,locator)

    def test_long_merged_nested_table_complete(self):
        capture=self.render('<table><tr><td rowspan="2">Catégorie</td><td>Première ligne</td></tr>'
            '<tr><td><table><tr><td>Table imbriquée</td></tr></table></td></tr>'+
            ''.join(f'<tr><td>Ligne {i}</td><td>Ne pas dépasser 10 mg</td></tr>' for i in range(80))+'</table>')
        self.assertGreater(capture.height,1800)
        self.assertEqual(png_dimensions(capture.png),(capture.width,capture.height))

    def test_wide_table_not_cropped_to_viewport(self):
        capture=self.render('<table style="width:2200px"><tr>'+''.join('<td>10 mg</td>' for _ in range(20))+'</tr></table>')
        self.assertGreaterEqual(capture.width,2200)

    def test_source_image_in_table_does_not_change_capture(self):
        plain = self.render('<table><tr><td>Texte</td></tr></table>')
        with_image = self.render('<table><tr><td><picture><img src="missing.png"></picture>'
                                 '<svg width="200" height="100"></svg>Texte</td></tr></table>')
        self.assertEqual(with_image.png, plain.png)

    def test_capture_expands_for_visible_overflow_and_ignores_hidden_nodes(self):
        capture = self.render('<table style="width:100px"><tr><td>'
                              '<span style="display:none">Masqué</span>'
                              '<span style="display:inline-block;position:relative;left:120px">Visible</span>'
                              '</td></tr></table>')
        self.assertGreater(capture.width, 140)

    def test_clipped_contents_refused(self):
        with self.assertRaisesRegex(ValueError,'tronqué|hors cadre'):
            self.render('<table><tr><td><div style="height:10px;overflow:hidden"><p>Ne pas administrer</p><p>Si insuffisance rénale</p></div></td></tr></table>')

    def test_empty_visible_span_does_not_extend_capture_off_page(self):
        table = '<table><tr><td>Texte{}</td></tr></table>'
        span = '<span style="visibility:visible;position:absolute;left:-120px;width:50px;height:20px">{}</span>'
        plain = self.render(table.format(''))
        self.assertEqual(self.render(table.format(span.format(' '))).png, plain.png)
        self.assertGreater(self.render(table.format(span.format('Texte visible'))).width, plain.width)
        self.assertGreater(self.render(table.format(span.format('<b></b>'))).width, plain.width)

    def test_capture_translates_negative_coordinates_without_changing_layout(self):
        body = '<table style="position:relative;left:-32px;top:-20px"><tr><td>Texte complet</td></tr></table>'
        plain = self.render('<table><tr><td>Texte complet</td></tr></table>')
        self.assertEqual(self.render(body).png, plain.png)

    def test_shared_browser_page_reuse_isolation_and_failure_continuation(self):
        raw=('<div id="tabpanel-rcp-panel"><script>window.medis28SourceRan=true</script>'
            '<table><tr><td>A</td></tr></table><table><tr><td><div style="height:5px;overflow:hidden">Texte tronqué</div></td></tr></table>'
            '<table><tr><td>C</td></tr></table><table><tr><td>D</td></tr></table>'
            '<table><tr><td>E</td></tr></table></div>').encode()
        locators=[TableLocation(raw_sha256=hashlib.sha256(raw).hexdigest(),panel_id='tabpanel-rcp-panel',
            node_path=[i]) for i in range(1,6)]
        counts={'launches':0,'loads':0,'closed':0};contexts=[]
        launch=BrowserType.launch;new_context=Browser.new_context;load=Page.set_content;close=BrowserContext.close
        async def counted_launch(instance,*args,**kwargs):
            counts['launches']+=1
            return await launch(instance,*args,**kwargs)
        async def checked_context(instance,*args,**kwargs):
            self.assertTrue(kwargs['offline']);self.assertFalse(kwargs['java_script_enabled'])
            self.assertEqual(kwargs['service_workers'],'block')
            context=await new_context(instance,*args,**kwargs)
            self.assertEqual(await context.cookies(),[])
            contexts.append(context)
            return context
        async def counted_load(instance,*args,**kwargs):
            counts['loads']+=1
            await load(instance,*args,**kwargs)
            self.assertEqual(await instance.locator('script').count(),0)
            self.assertTrue(await instance.evaluate('window.medis28SourceRan === undefined'))
        async def counted_close(instance,*args,**kwargs):
            counts['closed']+=1
            await close(instance,*args,**kwargs)
        with patch.object(BrowserType,'launch',counted_launch),patch.object(Browser,'new_context',checked_context), \
                patch.object(Page,'set_content',counted_load),patch.object(BrowserContext,'close',counted_close):
            batch=capture_tables(raw,locators,max_workers=2)
        self.assertEqual(counts,{'launches':1,'loads':2,'closed':2})
        self.assertIsNot(contexts[0],contexts[1])
        self.assertEqual((batch.browser_launches,batch.html_loads,batch.contexts),(1,2,2))
        self.assertIsInstance(batch.outcomes[1],ValueError)
        self.assertIn('Capture incomplète',str(batch.outcomes[1]))
        self.assertTrue(all(isinstance(batch.outcomes[i],Capture) for i in (0,2,3,4)))

    def test_pool_single_worker_and_load_failure(self):
        raw=b'<div id="tabpanel-rcp-panel"><table><tr><td>A</td></tr></table><table><tr><td>B</td></tr></table></div>'
        locators=[TableLocation(raw_sha256=hashlib.sha256(raw).hexdigest(),panel_id='tabpanel-rcp-panel',
            node_path=[i]) for i in (0,1)]
        batch=capture_tables(raw,locators,max_workers=1)
        self.assertEqual((batch.browser_launches,batch.html_loads,batch.contexts),(1,1,1))
        self.assertTrue(all(isinstance(item,Capture) for item in batch.outcomes))
        async def failed_load(*args,**kwargs):
            raise RuntimeError('HTML load interrupted')
        with patch.object(Page,'set_content',failed_load):
            failed=capture_tables(raw,locators,max_workers=1)
        self.assertTrue(all('HTML load interrupted' in str(item) for item in failed.outcomes))


if __name__=='__main__':unittest.main()
