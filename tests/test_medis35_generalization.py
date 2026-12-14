"""The new sample stays bounded, deterministic and disjoint from the old one."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from tests.support.medis35_generalization import select


class SelectionTests(unittest.TestCase):
    def test_twenty_distinct_cases_five_per_stratum_without_previous_pdf(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            catalog = root/'catalog.sqlite'
            (root/'results').mkdir()
            previous = root/'previous.json'
            previous.write_text(json.dumps(dict(documents=[dict(raw_sha256=f'{0:064x}')])) )
            with closing(sqlite3.connect(catalog)) as db, db:
                db.executescript('''CREATE TABLE bdpm_rcp_document_raw(sha256 TEXT,content BLOB);
                    CREATE TABLE bdpm_rcp_acquisition(id INTEGER,sha256 TEXT,source_url TEXT);
                    CREATE TABLE bdpm_rcp_association(acquisition_id INTEGER,cis TEXT,source TEXT);''')
                for i in range(41):
                    sha = f'{i:064x}'
                    db.execute('INSERT INTO bdpm_rcp_document_raw VALUES (?,?)',(sha,b'x'*(i+1)))
                    db.execute('INSERT INTO bdpm_rcp_acquisition VALUES (?,?,?)',
                        (i,sha,f'https://www.ema.europa.eu/fr/documents/product-information/drug-{i}-epar-product-information_fr.pdf'))
                    db.execute('INSERT INTO bdpm_rcp_association VALUES (?,?,?)',(i,str(i),'EMA'))
                    (root/'results'/(sha+'.json')).write_text(json.dumps(dict(block_kinds={'figure':i%4},
                        tool_statuses=[dict(name='PyMuPDF RAWDICT',parameters=dict(total_pages=i+1))])))
            before = catalog.read_bytes()
            a = select(catalog,previous,root/'sample-a.json')
            b = select(catalog,previous,root/'sample-b.json')
            self.assertEqual(a,b)
            self.assertEqual(len(a['documents']),20)
            self.assertEqual(len({r['raw_sha256'] for r in a['documents']}),20)
            self.assertNotIn(f'{0:064x}',{r['raw_sha256'] for r in a['documents']})
            for q in range(1,5):
                self.assertEqual(sum(r['reason'].startswith(f'Q{q} ') for r in a['documents']),5)
            self.assertEqual(catalog.read_bytes(),before)


if __name__ == '__main__':
    unittest.main()
