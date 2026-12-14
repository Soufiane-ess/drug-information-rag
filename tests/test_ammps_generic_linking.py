"""Offline commercial identity linking, ambiguity boundaries and transaction safety."""

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from drug_data_sync.ammps.generic_linking import (
    MATCH_METHOD, Drug, Member, classify, comparison_identity, link_generic_drugs,
)
from drug_data_sync.ammps.importer import create_schema
from drug_data_sync.ammps.normalization import normalize_snapshot
from drug_data_sync.ammps.form_presentation import normalize_form_presentations
from tests.support.validate_ammps_generic_links import protected_fingerprints, validate


class ComparisonTests(unittest.TestCase):
    drug = Drug(1, 'TEST', '5 MG', 'COMPRIME', 'BOITE DE 30', 'LAB')
    specialty = 'TEST 5 MG COMPRIME BOITE DE 30'

    def test_unique_match_and_layout_case_only(self):
        for specialty in (self.specialty, ' test\t5 mg\ncomprime  boite de 30 '):
            link, = classify([self.drug], [Member(7, specialty, 'LAB')])
            self.assertEqual(tuple(link), (7, 1, MATCH_METHOD, 'MATCHED'))
        self.assertEqual(comparison_identity('  µg '), 'ΜG')

    def test_epi_is_verbatim_not_folded_or_aliased(self):
        for epi in ('lab', ' LAB', 'LAB ', 'LÁB', '', 'NA', '-', None):
            with self.subTest(epi=epi):
                link, = classify([self.drug], [Member(7, self.specialty, epi)])
                self.assertEqual(tuple(link), (7, None, None, 'NOT_MATCHED'))

    def test_pharma_tokens_accents_and_punctuation_are_not_aliased(self):
        for text in (self.specialty.replace('COMPRIME', 'COMPRIMÉ'),
                     self.specialty.replace('TEST', 'TEST.'),
                     self.specialty.replace('COMPRIME', 'COMPRIMES'),
                     self.specialty.replace('5 MG', '0.005 G'),
                     self.specialty.replace('30', '60')):
            self.assertEqual(classify([self.drug], [Member(7,text,'LAB')])[0].match_status, 'NOT_MATCHED')

    def test_both_sides_require_uniqueness_including_cross_group_duplicates(self):
        duplicate = self.drug._replace(id=2)
        for drugs, members in [([self.drug, duplicate], [Member(7,self.specialty,'LAB')]),
                               ([self.drug], [Member(7,self.specialty,'LAB'), Member(8,self.specialty.lower(),'LAB')]),
                               ([self.drug, duplicate], [Member(7,self.specialty,'LAB'), Member(8,self.specialty,'LAB')])]:
            links = classify(drugs, members)
            self.assertTrue(all(tuple(r)[1:] == (None, None, 'AMBIGUOUS') for r in links))
        # Duplicates having no main-list candidate remain NOT_MATCHED, not an invented relation.
        self.assertEqual([r.match_status for r in classify([], [Member(7,self.specialty,'LAB'), Member(8,self.specialty,'LAB')])],
                         ['NOT_MATCHED','NOT_MATCHED'])

    def test_placeholder_and_unmatched_members_are_explicit(self):
        for value in (None, '', ' \n ', '-', 'NA', ' na '):
            self.assertEqual(tuple(classify([self.drug], [Member(7,value,'LAB')])[0]),
                             (7,None,None,'PLACEHOLDER'))
        self.assertEqual(tuple(classify([self.drug], [Member(8,'OTHER','LAB')])[0]),
                         (8,None,None,'NOT_MATCHED'))
        self.assertEqual(classify([self.drug._replace(name=None)], [Member(7,'5 MG COMPRIME BOITE DE 30','LAB')])[0].match_status,
                         'NOT_MATCHED')


class LinkPersistenceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name)/'ammps.sqlite'
        with closing(sqlite3.connect(self.database)) as connection, connection:
            create_schema(connection)
            connection.executemany('INSERT INTO ammps_snapshot VALUES (?,?,?)', [('first','date','path'),('other','date','path')])
            connection.executemany('''INSERT INTO ammps_drug
                (id,snapshot_id,name,dosage,forme,presentation,epi,pp_gn,active_ingredient) VALUES (?,?,?,?,?,?,?,?,?)''', [
                (1,'first','TEST','5 MG','COMPRIME','BOITE DE 30','LAB','PP','A'),
                (2,'other','TEST','5 MG','COMPRIME','BOITE DE 30','LAB','GN','A')])
            connection.executemany('''INSERT INTO ammps_generic_group
                (id,snapshot_id,active_ingredient,generic_group,administration_route,source_page) VALUES (?,?,?,?,?,?)''', [
                (1,'first','','A 5 MG COMPRIME','ORALE',1), (2,'other','','A 5 MG COMPRIME','ORALE',2)])
            connection.executemany('''INSERT INTO ammps_generic_drug
                (id,generic_group_id,type,pharmaceutical_specialty,epi,ean13) VALUES (?,?,?,?,?,?)''', [
                (1,1,'G','TEST 5 MG COMPRIME BOITE DE 30','LAB','012345678901'),
                (2,1,'P','OTHER 10 MG COMPRIME BOITE DE 10','LAB','01234567890123'),
                (3,1,'-','-','-','-'),
                (4,2,'P','TEST 5 MG COMPRIME BOITE DE 30','LAB','NA')])
        for snapshot in ('first','other'):
            normalize_snapshot(self.database,snapshot)
            normalize_form_presentations(self.database,snapshot)

    def rows(self):
        with closing(sqlite3.connect(self.database)) as connection:
            return connection.execute('SELECT * FROM ammps_generic_drug_link ORDER BY ammps_generic_drug_id').fetchall()

    def test_deterministic_rerun_preserves_sources_normalizations_ean_and_classifications(self):
        before = protected_fingerprints(self.database)
        summary = link_generic_drugs(self.database,'first')
        self.assertEqual(tuple(summary), (3,1,1,0,1))
        rows = self.rows()
        self.assertEqual(rows, [(1,1,MATCH_METHOD,'MATCHED'), (2,None,None,'NOT_MATCHED'), (3,None,None,'PLACEHOLDER')])
        self.assertEqual(link_generic_drugs(self.database,'first'),summary)
        self.assertEqual(self.rows(),rows)
        self.assertEqual(protected_fingerprints(self.database),before)
        report = validate(self.database,'first')
        self.assertEqual(report['projection_mismatches'],0)
        self.assertEqual(report['foreign_key_violations'],[])
        self.assertEqual(report['type_pp_gn'],[dict(type='G',pp_gn='PP',count=1)])
        self.assertEqual(report['ean']['lengths'],{12:1,14:1})
        self.assertEqual(report['whitespace_uppercase_overlap']['one_to_one_keys'],1)

    def test_scope_and_stale_links_replaced(self):
        link_generic_drugs(self.database,'first')
        link_generic_drugs(self.database,'other')
        other = self.rows()[-1]
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE ammps_generic_drug SET epi='lab' WHERE id=1")
        link_generic_drugs(self.database,'first')
        self.assertEqual(self.rows()[0],(1,None,None,'NOT_MATCHED'))
        self.assertEqual(self.rows()[-1],other)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE ammps_generic_drug SET epi='LAB' WHERE id=1")
        link_generic_drugs(self.database,'first')
        self.assertEqual(self.rows()[0],(1,1,MATCH_METHOD,'MATCHED'))

    def test_controlled_failure_rolls_back_replacement(self):
        link_generic_drugs(self.database,'first')
        before = self.rows(), protected_fingerprints(self.database)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('''CREATE TRIGGER fail_link BEFORE INSERT ON ammps_generic_drug_link
                WHEN NEW.ammps_generic_drug_id=2 BEGIN SELECT RAISE(ABORT,'controlled failure'); END''')
        with self.assertRaisesRegex(sqlite3.IntegrityError,'controlled failure'):
            link_generic_drugs(self.database,'first')
        self.assertEqual((self.rows(),protected_fingerprints(self.database)),before)

    def test_constraints_fk_unique_status_and_cascade(self):
        link_generic_drugs(self.database,'first')
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute('PRAGMA foreign_keys=ON')
            for values in [(9,None,None,'NOT_MATCHED'), (4,999,MATCH_METHOD,'MATCHED'),
                           (4,1,MATCH_METHOD,'MATCHED'), (4,None,MATCH_METHOD,'NOT_MATCHED'),
                           (4,None,None,'MATCHED'), (4,2,None,'AMBIGUOUS')]:
                with self.subTest(values=values), self.assertRaises(sqlite3.IntegrityError):
                    connection.execute('INSERT INTO ammps_generic_drug_link VALUES (?,?,?,?)', values)
                connection.rollback()
            with connection:
                connection.execute('DELETE FROM ammps_generic_drug WHERE id=1')
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM ammps_generic_drug_link WHERE ammps_generic_drug_id=1').fetchone()[0],0)
            self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(),[])
        link_generic_drugs(self.database,'other')
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('PRAGMA foreign_keys=ON')
            connection.execute('DELETE FROM ammps_drug WHERE id=2')
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM ammps_generic_drug_link WHERE ammps_generic_drug_id=4').fetchone()[0],0)

    def test_unknown_snapshot_and_missing_database_do_not_create_state(self):
        before = protected_fingerprints(self.database)
        with self.assertRaisesRegex(ValueError,'Snapshot not found'):
            link_generic_drugs(self.database,'absent')
        self.assertEqual(protected_fingerprints(self.database),before)
        missing = self.database.parent/'absent.sqlite'
        with self.assertRaises(sqlite3.OperationalError):
            link_generic_drugs(missing,'first')
        self.assertFalse(missing.exists())

    def test_validator_exposes_stored_vs_expected(self):
        link_generic_drugs(self.database,'first')
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE ammps_generic_drug_link SET ammps_drug_id=NULL,match_method=NULL,match_status='NOT_MATCHED' WHERE ammps_generic_drug_id=1")
        report = validate(self.database,'first')
        self.assertEqual(report['projection_mismatches'],1)
        self.assertEqual(report['mismatch_examples'][0]['stored_link'],(1,None,None,'NOT_MATCHED'))
        self.assertEqual(report['mismatch_examples'][0]['expected_link'],(1,1,MATCH_METHOD,'MATCHED'))


if __name__ == '__main__':
    unittest.main()
