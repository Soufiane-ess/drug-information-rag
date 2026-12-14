"""Local resolution using the existing importers/projections, without external services."""

from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from openpyxl import Workbook

from drug_data_sync.ammps.importer import create_schema
from drug_data_sync.ammps.normalization import normalize_snapshot
from drug_data_sync.ammps.generic_normalization import normalize_generic_groups
from drug_data_sync.cnops.importer import CNOPSImporter, COLUMNS
from active_substance_resolution import ActiveSubstanceResolver
from active_substance_resolution.resolver import name_keys


class ResolverTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.ammps = self.root/'ammps.sqlite'
        self.cnops = self.root/'cnops.sqlite'
        with closing(sqlite3.connect(self.ammps)) as c,c:
            create_schema(c)
            c.executemany('INSERT INTO ammps_snapshot VALUES (?,?,?)',[('selected','2026-10-26T12:00:00Z','path'),('other','2026-10-25T12:00:00Z','path')])
            main = [
                (1,'BRAND','LIDOCAÏNE (CHLORHYDRATE)','5 MG'),
                (2,'brand','LIDOCAINE (CHLORHYDRATE)','10 MG'),
                (3,'MULTI','A // B','5 MG / 10 MG'),(4,'MULTI','B // A','10 MG / 5 MG'),
                (5,'CONFLICT','A','5 MG'),(6,'CONFLICT','B','5 MG'),
                (7,'PARTIAL','A // NA','5 MG / 10 MG'),(8,'FALLBACK','NA','-'),
                (9,'MAIN WITHDRAWN','A','5 MG'),(10,'NOSTRENGTH','C','-'),
                (11,'QUALIFIER','A (HYDRATE)','5 MG'),(12,'QUALIFIER','A','5 MG'),
                (13,'SINGLESLASH','A / B','5 MG / 10 MG'),(14,'DROP PROJECTION','A','5 MG'),
                (15,'INCOMPLETE CONTRADICTION','A','5 MG'),(16,'INCOMPLETE CONTRADICTION','A // NA','5 MG'),
                (17,'BRAND PLUS','B','5 MG'),(18,'MAIN RETIRED ONLY','A','5 MG')]
            c.executemany('''INSERT INTO ammps_drug
                (id,snapshot_id,name,active_ingredient,dosage,forme,presentation) VALUES (?,'selected',?,?,?,'COMPRIME','BOITE DE 30')''',main)
            c.execute("UPDATE ammps_drug SET amm_status='AMM RETIREE',commercialization_status='Retiré du Marché' WHERE id IN (9,18)")
            c.execute("INSERT INTO ammps_drug (id,snapshot_id,name,active_ingredient) VALUES (99,'other','BRAND','OTHER')")
            groups = [(1,'GABAPENTINE 300 MG GELULE'),(2,'A // B 1 MG / 2 MG COMPRIME'),
                      (3,'A 0,02 CREME'),(4,'B 5 MG COMPRIME'),(5,'A // B - UNKNOWN'),(6,'A 5 MG COMPRIME')]
            c.executemany("INSERT INTO ammps_generic_group (id,snapshot_id,generic_group,administration_route) VALUES (?,'selected',?,'ORALE')",groups)
            members = [(1,1,'GABANAT 300 MG GELULE BOITE DE 30'),(2,2,'RMMGDUO 1 MG / 2 MG COMPRIME BOITE DE 30'),
                       (3,3,'CREAMLOCAL 0,02 CREME TUBE DE 10 G'),(4,4,'FALLBACK 5 MG COMPRIME BOITE DE 30'),
                       (5,4,'INCOMPLETE CONTRADICTION 5 MG COMPRIME BOITE DE 30'),
                       (6,5,'GROUPUNKNOWN 5 MG COMPRIME BOITE DE 30'),
                       (7,1,'RMMGCONFLICT 300 MG GELULE BOITE DE 30'),(8,4,'RMMGCONFLICT 5 MG COMPRIME BOITE DE 30'),
                       (9,5,'CNOPSFALL 500 MG COMPRIME BOITE DE 30'),(10,6,'MAIN WITHDRAWN 5 MG COMPRIME BOITE DE 30')]
            c.executemany('INSERT INTO ammps_generic_drug (id,generic_group_id,pharmaceutical_specialty) VALUES (?,?,?)',members)
            withdrawn = [(1,'WITHDRAWN ONLY','A // B'),(2,'WITHDRAWN UNKNOWN','NA'),
                         (3,'WITHDRAWN AMBIG','A'),(4,'WITHDRAWN AMBIG','B'),(5,'MAIN WITHDRAWN','A')]
            c.executemany("INSERT INTO ammps_withdrawn_drug (id,snapshot_id,name,active_ingredient,commercialization_status) VALUES (?,'selected',?,?,'Retiré du Marché')",withdrawn)
        normalize_snapshot(self.ammps,'selected')
        normalize_snapshot(self.ammps,'other')
        normalize_generic_groups(self.ammps,'selected')
        with closing(sqlite3.connect(self.ammps)) as c,c:
            c.execute('DELETE FROM ammps_active_ingredient_normalized WHERE ammps_drug_id=14')
        workbook=Workbook()
        sheet=workbook.active
        sheet.title='Réf. des médicaments'
        sheet.append(COLUMNS)
        for code,name,active in [('C1','CNOPSFALL 500 MG','PARACETAMOL'),('C2','CNOPSFALL 250 MG','PARACETAMOL'),
                                 ('C3','CNOPSCOMB','AMOXICILLINE/ACIDE CLAVULANIQUE'),
                                 ('C4','PARTIAL','A'),('C5','DROP PROJECTION','A'),('C6','CONFLICT','A')]:
            dosage,unit=('500/62.5','MG/MG') if code=='C3' else ('500','MG')
            sheet.append((code,name,active,dosage,unit,'COMPRIME','BOITE DE 30',None,None,None,None,None))
        xlsx=self.root/'cnops.xlsx'
        workbook.save(xlsx)
        workbook.close()
        CNOPSImporter(self.cnops).import_xlsx(xlsx)
        self.resolver=ActiveSubstanceResolver(self.ammps,self.cnops,snapshot_id='selected')

    def test_direct_ammps_and_presentations_converge(self):
        r=self.resolver.resolve('  bránd ')
        self.assertEqual((r.status,r.source,r.active_substances),('RESOLVED','AMMPS',('LIDOCAINE (CHLORHYDRATE)',)))
        self.assertEqual([c.record_id for c in r.candidates],[1,2])
        self.assertEqual(r.original_query,'  bránd ')
        self.assertTrue(all(c.snapshot_id=='selected' for c in r.candidates))
        self.assertEqual(self.resolver.resolve('NOSTRENGTH').status,'RESOLVED')

    def test_sets_ignore_order_and_preserve_qualifiers(self):
        r=self.resolver.resolve('MULTI')
        self.assertEqual(r.status,'RESOLVED')
        self.assertEqual(r.active_substances,('A','B'))
        self.assertEqual(self.resolver.resolve('QUALIFIER').status,'AMBIGUOUS')

    def test_rmmg_fallback_no_commercial_link_required(self):
        with closing(sqlite3.connect(self.ammps)) as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='ammps_generic_drug_link'").fetchone()[0],0)
        for name,substances in [('GABANAT',('GABAPENTINE',)),('RMMGDUO',('A','B')),('FALLBACK',('B',))]:
            r=self.resolver.resolve(name)
            self.assertEqual((r.status,r.source,r.active_substances),('RESOLVED','RMMG',substances))
            self.assertIsNotNone(r.candidates[-1].group_id)
        cream=self.resolver.resolve('CREAMLOCAL')
        self.assertEqual(cream.status,'RESOLVED')
        self.assertEqual(cream.candidates[0].group_identity_status,'UNRESOLVED')

    def test_cnops_fallback_and_existing_multiple_ingredients(self):
        for name,expected in [('CNOPSFALL',('PARACETAMOL',)),('CNOPSCOMB',('ACIDE CLAVULANIQUE','AMOXICILLINE')),
                              ('PARTIAL',('A',)),('DROP PROJECTION',('A',))]:
            r=self.resolver.resolve(name)
            self.assertEqual((r.status,r.source,r.active_substances),('RESOLVED','CNOPS',expected))
            self.assertTrue(any(isinstance(c.record_id,str) for c in r.candidates))

    def test_withdrawn_fallback_and_mandatory_flags_even_without_identity(self):
        r=self.resolver.resolve('WITHDRAWN ONLY')
        self.assertEqual((r.status,r.source,r.active_substances,r.withdrawn),('RESOLVED','AMMPS_WITHDRAWN',('A','B'),True))
        self.assertEqual(r.withdrawal_evidence[0].record_id,1)
        for name,status in [('WITHDRAWN UNKNOWN','UNRESOLVED'),('WITHDRAWN AMBIG','AMBIGUOUS')]:
            r=self.resolver.resolve(name)
            self.assertEqual(r.status,status)
            self.assertTrue(r.withdrawn)
            self.assertTrue(r.withdrawal_evidence)
        for name in ('MAIN WITHDRAWN','MAIN RETIRED ONLY'):
            r=self.resolver.resolve(name)
            self.assertEqual(r.source,'AMMPS')
            self.assertTrue(r.withdrawn)
            self.assertTrue(r.withdrawal_evidence)
        full=self.resolver.resolve('MAIN WITHDRAWN 5 MG COMPRIME BOITE DE 30')
        self.assertEqual(full.source,'RMMG')
        self.assertTrue(full.withdrawn)

    def test_conflicts_are_not_hidden_by_fallback_or_partial_unknown_rows(self):
        for name in ('CONFLICT','RMMGCONFLICT','INCOMPLETE CONTRADICTION'):
            r=self.resolver.resolve(name)
            self.assertEqual(r.status,'AMBIGUOUS')
            self.assertEqual(r.active_substances,())
            self.assertGreater(len({c.active_substances for c in r.candidates if c.unresolved_reason is None}),1)

    def test_unknown_incomplete_and_unsupported_separator_stay_unresolved(self):
        for name in ('Unknown','GROUPUNKNOWN','SINGLESLASH','', 'NA'):
            r=self.resolver.resolve(name)
            self.assertEqual((r.status,r.source,r.active_substances),('UNRESOLVED',None,()))
        self.assertEqual(name_keys('BRAND PLUS'),('BRAND PLUS',))
        self.assertEqual(name_keys('BRAND 500MG'),('BRAND 500MG','BRAND'))

    def test_incomplete_presentations_are_not_ignored_to_manufacture_convergence(self):
        with closing(sqlite3.connect(self.ammps)) as c,c:
            c.execute("INSERT INTO ammps_drug (id,snapshot_id,name,active_ingredient) VALUES (100,'selected','BRAND','NA')")
        resolver=ActiveSubstanceResolver(self.ammps,self.cnops,snapshot_id='selected')
        self.assertEqual(resolver.resolve('BRAND').status,'UNRESOLVED')

    def test_complete_higher_priority_source_wins_without_commercial_matching(self):
        with closing(sqlite3.connect(self.ammps)) as c,c:
            c.execute("UPDATE ammps_drug SET active_ingredient='A' WHERE name='FALLBACK'")
        normalize_snapshot(self.ammps,'selected')
        resolver=ActiveSubstanceResolver(self.ammps,self.cnops,snapshot_id='selected')
        result=resolver.resolve('FALLBACK')
        self.assertEqual((result.status,result.source,result.active_substances),('RESOLVED','AMMPS',('A',)))

    def test_read_only_repeatability_and_snapshot_configuration(self):
        before=[hashlib.sha256(p.read_bytes()).hexdigest() for p in (self.ammps,self.cnops)]
        queries=self.resolver.available_queries()
        first=[self.resolver.resolve(q) for q in queries]
        self.assertEqual(first,[self.resolver.resolve(q) for q in queries])
        self.assertEqual(before,[hashlib.sha256(p.read_bytes()).hexdigest() for p in (self.ammps,self.cnops)])
        latest=ActiveSubstanceResolver(self.ammps)
        self.assertEqual(latest.snapshot_id,'selected')
        with self.assertRaisesRegex(ValueError,'Snapshot not found'):
            ActiveSubstanceResolver(self.ammps,snapshot_id='missing')
        missing=self.root/'missing.sqlite'
        with self.assertRaises(sqlite3.OperationalError):
            ActiveSubstanceResolver(missing,snapshot_id='selected')
        self.assertFalse(missing.exists())

    def test_offline_cli_and_cnops_only_api(self):
        self.assertEqual(ActiveSubstanceResolver(cnops_database=self.cnops).resolve('CNOPSCOMB').source,'CNOPS')
        result=subprocess.run([sys.executable,'-m','active_substance_resolution','RMMGDUO','--ammps-db',str(self.ammps),
                               '--snapshot','selected'],capture_output=True,text=True,timeout=30)
        self.assertEqual(result.returncode,0,result.stderr)
        payload=json.loads(result.stdout)
        self.assertEqual(payload['active_substances'],['A','B'])
        self.assertEqual(payload['source'],'RMMG')


    def test_default_snapshot_uses_creation_time_not_id_or_insertion_order(self):
        with closing(sqlite3.connect(self.ammps)) as c,c:
            # Lexically larger ID, inserted last, but chronologically older.
            c.execute("INSERT INTO ammps_snapshot VALUES ('zzz-older','2020-01-01T00:00:00Z','path')")
        before=hashlib.sha256(self.ammps.read_bytes()).hexdigest()
        resolver=ActiveSubstanceResolver(self.ammps)
        result=resolver.resolve('BRAND')
        self.assertEqual(resolver.snapshot_id,'selected')
        self.assertEqual(result.active_substances,('LIDOCAINE (CHLORHYDRATE)',))
        self.assertTrue(all(c.snapshot_id=='selected' for c in result.candidates))
        self.assertEqual(before,hashlib.sha256(self.ammps.read_bytes()).hexdigest())

    def test_explicit_older_snapshot_is_honored_without_merging_versions(self):
        normalize_snapshot(self.ammps,'other')
        resolver=ActiveSubstanceResolver(self.ammps,snapshot_id='other')
        result=resolver.resolve('BRAND')
        self.assertEqual(resolver.snapshot_id,'other')
        self.assertEqual(result.active_substances,('OTHER',))
        self.assertTrue(all(c.snapshot_id=='other' for c in result.candidates))
        self.assertEqual(resolver.resolve('RMMGDUO').status,'UNRESOLVED')

    def test_latest_timestamp_handles_offsets_and_ties_deterministically(self):
        with closing(sqlite3.connect(self.ammps)) as c,c:
            c.execute("UPDATE ammps_snapshot SET created_at='2026-10-26T13:00:00+02:00' WHERE id='other'")
        self.assertEqual(ActiveSubstanceResolver(self.ammps).snapshot_id,'selected')
        with closing(sqlite3.connect(self.ammps)) as c,c:
            c.execute("UPDATE ammps_snapshot SET created_at='2026-10-26T12:00:00Z'")
        self.assertEqual(ActiveSubstanceResolver(self.ammps).snapshot_id,'selected')

    def test_empty_snapshot_registry_is_a_configuration_error(self):
        empty=self.root/'empty.sqlite'
        with closing(sqlite3.connect(empty)) as c,c:
            create_schema(c)
        with self.assertRaisesRegex(ValueError,'No AMMPS snapshots available'):
            ActiveSubstanceResolver(empty)

    def test_cli_without_snapshot_selects_latest(self):
        result=subprocess.run([sys.executable,'-m','active_substance_resolution','RMMGDUO',
                               '--ammps-db',str(self.ammps)],capture_output=True,text=True,timeout=30)
        self.assertEqual(result.returncode,0,result.stderr)
        payload=json.loads(result.stdout)
        self.assertEqual(payload['active_substances'],['A','B'])
        self.assertTrue(all(c['snapshot_id']=='selected' for c in payload['candidates']))


if __name__=='__main__':
    unittest.main()
