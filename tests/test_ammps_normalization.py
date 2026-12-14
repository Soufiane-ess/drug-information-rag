"""Conservative AMMPS parsing and transactional projection, without live HTTP."""

from contextlib import closing
from decimal import localcontext
from pathlib import Path
import sqlite3
import tempfile
import unittest

from drug_data_sync.ammps.importer import create_schema
from drug_data_sync.ammps.normalization import (
    Strength, ingredient_key, normalize_ingredients, normalize_snapshot, parse_strengths,
)
from tests.support.validate_ammps_normalization import source_fingerprints, validate


class IngredientTests(unittest.TestCase):
    def test_key_preserves_pharmaceutical_qualifiers(self):
        self.assertEqual(ingredient_key('  chlorhydrate   de LIDOCAÏNE (MONOHYDRATÉ)  '),
                         'CHLORHYDRATE DE LIDOCAINE (MONOHYDRATE)')
        self.assertEqual(ingredient_key('D’ALFUZOSINE‐ACÉTATE'), "D'ALFUZOSINE-ACETATE")
        self.assertEqual(ingredient_key('CALCIUM (CARBONATE) // VITAMINE D3'),
                         'CALCIUM (CARBONATE) // VITAMINE D3')

    def test_only_explicit_double_slash_splits_and_raw_is_exact(self):
        rows = normalize_ingredients('AMOXICILLINE // ACIDE CLAVULANIQUE', '500 MG / 62,5 MG')
        self.assertEqual([(r.position, r.ingredient_raw) for r in rows],
                         [(1, 'AMOXICILLINE '), (2, ' ACIDE CLAVULANIQUE')])
        self.assertEqual([r.strength.strength_value for r in rows], ['500', '62.5'])
        self.assertEqual(len(normalize_ingredients('IRBESARTAN /HYDROCHLOROTHIAZIDE', '300 MG / 25 MG')), 1)
        self.assertEqual(len(normalize_ingredients('A + B', '5 MG')), 1)

    def test_placeholder_ingredients_are_not_invented_or_realigned(self):
        for value in (None, '', ' ', 'NA', ' na ', '-'):
            self.assertEqual(normalize_ingredients(value, '5 MG'), [])
        rows = normalize_ingredients('A // NA // B', '1 MG / 2 MG / 3 MG')
        self.assertEqual([r.position for r in rows], [1, 3])
        self.assertTrue(all(r.strength == Strength() for r in rows))
        rows = normalize_ingredients('A //// B', '-')
        self.assertEqual([r.position for r in rows], [1, 3])
        self.assertTrue(all(r.strength.strength_status == 'MISSING' for r in rows))


class StrengthTests(unittest.TestCase):
    def test_single_quantity_and_decimal_values(self):
        self.assertEqual(parse_strengths('5 MG', 1), [Strength('5', 'MG', strength_status='PARSED')])
        self.assertEqual(parse_strengths(' 0,002140 G ', 1), [Strength('0.00214', 'G', strength_status='PARSED')])
        self.assertEqual(parse_strengths('0.000 µG', 1), [Strength('0', 'µG', strength_status='PARSED')])
        self.assertEqual(parse_strengths('.5 ML', 1), [Strength('0.5', 'ML', strength_status='PARSED')])
        self.assertEqual(parse_strengths('1%', 1), [Strength('1', '%', strength_status='PARSED')])
        with localcontext() as context:
            context.prec = 3
            result = parse_strengths('123456789.123456789 MG', 1)[0]
        self.assertEqual(result.strength_value, '123456789.123456789')

    def test_concentration_implicit_and_explicit_basis(self):
        for value, expected in [('5 MG / ML', Strength('5', 'MG', '1', 'ML', 'PARSED')),
                                ('100 MG / 5 ML', Strength('100', 'MG', '5', 'ML', 'PARSED')),
                                ('250 MBQ   /    ML', Strength('250', 'MBQ', '1', 'ML', 'PARSED')),
                                ('99,75 G / 100 G', Strength('99.75', 'G', '100', 'G', 'PARSED')),
                                ('100 µG / H', Strength('100', 'µG', '1', 'H', 'PARSED'))]:
            with self.subTest(value=value):
                self.assertEqual(parse_strengths(value, 1), [expected])
        self.assertEqual(parse_strengths('5\tMG\n/\n1,00\tML', 1),
                         [Strength('5', 'MG', '1', 'ML', 'PARSED')])

    def test_observed_units_are_preserved_without_conversion(self):
        for unit in ('MG', 'G', 'µG', 'µg', 'μG', 'ML', 'UI', 'U', 'MBQ', 'GBQ',
                     'MUI', 'KUI', 'IR', 'U.CEIP', 'UNITES', 'DOSE'):
            with self.subTest(unit=unit):
                self.assertEqual(parse_strengths(f'5 {unit}', 1)[0],
                                 Strength('5', unit, strength_status='PARSED'))
        self.assertEqual(parse_strengths('2000 UI ANTI XA / 0,2 ML', 1),
                         [Strength('2000', 'UI ANTI XA', '0.2', 'ML', 'PARSED')])
        self.assertEqual(parse_strengths('320 MG I / ML', 1),
                         [Strength('320', 'MG I', '1', 'ML', 'PARSED')])

    def test_complete_multi_ingredient_sequences(self):
        self.assertEqual(parse_strengths('1 G / 125 MG', 2),
                         [Strength('1', 'G', strength_status='PARSED'),
                          Strength('125', 'MG', strength_status='PARSED')])
        rows = parse_strengths('0,5 G / 0,002 G / 0,02 G', 3)
        self.assertEqual([r.strength_value for r in rows], ['0.5', '0.002', '0.02'])
        self.assertEqual([r.strength_unit for r in rows], ['G', 'G', 'G'])
        self.assertTrue(all(r.strength_status == 'PARSED' for r in rows))
        self.assertEqual([r.strength_unit for r in parse_strengths('1,5 MUI / 250 MG', 2)], ['MUI', 'MG'])

    def test_missing_dosage_and_no_ingredients(self):
        for value in (None, '', '\t', '-', 'NA', ' na '):
            self.assertEqual(parse_strengths(value, 2), [Strength(strength_status='MISSING')] * 2)
        self.assertEqual(parse_strengths('5 MG', 0), [])

    def test_ambiguous_real_patterns_are_all_or_none_unresolved(self):
        cases = [
            ('1 MG / 500 MG', 1),       # AVANDAMET: one ingredient is listed.
            ('250 MG / 5 ML', 2),       # ACLAV: insufficient ingredient quantities.
            ('100 MG / 12,5 MG / ML', 2),  # Shared denominator not explicitly distributed.
            ('60 / 2,5 MG', 2),         # ACTIFED RHUME: missing unit on first number.
            ('35 MG + 1000 MG / 880 UI', 3),
            ('20 MG / ML + 5 MG / ML', 2),
            ('15 MG / 5 ML (0,30%)', 1),
            ('0.05', 1), ('5.0E-5', 1),
            ('50 µG / 0,5 G', 2),       # DAIVOBET: mass-basis interpretation possible.
            ('0,936 G / 0,26 G / 0,26 G / 0,021 G / 0,105 G / 0,0026 G / 0,00 26 G', 7),
            ('15 MG / 15 MG / 10 MG / 0,01 MG / 50 MG / 23 MG / 0,15 MG / 500 MG / 0,4 MG / 100 MG 2 / 100 MG 3 / 10 MG', 12),
            ('5 MG / 0 ML', 1), ('5 UNKNOWN', 1), ('10 000 UI', 1),
            ('(250 MG / 50 MG / 150 MG)', 3),
        ]
        for value, count in cases:
            with self.subTest(value=value):
                self.assertEqual(parse_strengths(value, count), [Strength()] * count)


class ProjectionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / 'ammps.sqlite'
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('PRAGMA foreign_keys=ON')
            create_schema(connection)
            connection.executemany('INSERT INTO ammps_snapshot VALUES (?, ?, ?)',
                                   [('first', 'date', 'source'), ('second', 'date', 'other')])
            connection.executemany('''INSERT INTO ammps_drug
                (id, snapshot_id, name, active_ingredient, dosage, forme, presentation)
                VALUES (?, ?, ?, ?, ?, ?, ?)''', [
                (1, 'first', 'A.V.T.', 'A // B // C', '0,5 G / 0,002 G / 0,02 G', 'RAW FORM', 'RAW PACK'),
                (2, 'first', 'No ingredient', 'NA', 'NA', '', '-'),
                (3, 'first', 'Missing', 'PARACÉTAMOL', '-', '', ''),
                (4, 'first', 'Ambiguous', 'A // B', '5 MG / ML', '', ''),
                (5, 'second', 'Other snapshot', 'A', '5 MG', '', '')])

    def source_rows(self):
        with closing(sqlite3.connect(self.database)) as connection:
            return {table: (connection.execute(f'SELECT * FROM {table} ORDER BY id').fetchall(),
                            connection.execute('SELECT sql FROM sqlite_master WHERE name=?', (table,)).fetchone())
                    for table in ('ammps_snapshot', 'ammps_drug', 'ammps_withdrawn_drug',
                                  'ammps_generic_group', 'ammps_generic_drug')}

    def normalized_rows(self):
        with closing(sqlite3.connect(self.database)) as connection:
            return connection.execute('SELECT * FROM ammps_active_ingredient_normalized ORDER BY ammps_drug_id, position').fetchall()

    def test_persistence_rerun_and_source_tables_unchanged(self):
        before = self.source_rows()
        result = normalize_snapshot(self.database, 'first')
        self.assertEqual(tuple(result), (4, 6, 3, 1, 2))
        rows = self.normalized_rows()
        self.assertEqual(rows[0], (1, 1, 'A ', 'A', '0.5', 'G', None, None, 'PARSED'))
        self.assertEqual(rows[3][3], 'PARACETAMOL')
        self.assertEqual(normalize_snapshot(self.database, 'first'), result)
        self.assertEqual(self.normalized_rows(), rows)
        self.assertEqual(self.source_rows(), before)
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])
            columns = connection.execute('PRAGMA table_info(ammps_active_ingredient_normalized)').fetchall()
            self.assertEqual({r[1]:r[2] for r in columns if r[1].startswith('strength_')},
                             {f:'TEXT' for f in ('strength_value','strength_unit','strength_basis_value',
                                                'strength_basis_unit','strength_status')})

    def test_other_snapshots_are_preserved(self):
        normalize_snapshot(self.database, 'second')
        other = self.normalized_rows()
        normalize_snapshot(self.database, 'first')
        self.assertEqual([r for r in self.normalized_rows() if r[0]==5], other)

    def test_read_only_validator_detects_wrong_persisted_value(self):
        normalize_snapshot(self.database, 'first')
        source_before = source_fingerprints(self.database)
        self.assertEqual(validate(self.database, 'first')['projection_mismatches'], 0)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('''UPDATE ammps_active_ingredient_normalized SET strength_value='9'
                WHERE ammps_drug_id=1 AND position=1''')
        self.assertEqual(validate(self.database, 'first')['projection_mismatches'], 1)
        self.assertEqual(source_fingerprints(self.database), source_before)

    def test_stale_projection_replaced_after_source_change(self):
        normalize_snapshot(self.database, 'first')
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE ammps_drug SET active_ingredient='C', dosage='5 MG / ML' WHERE id=1")
        normalize_snapshot(self.database, 'first')
        rows = [r for r in self.normalized_rows() if r[0]==1]
        self.assertEqual(rows, [(1,1,'C','C','5','MG','1','ML','PARSED')])
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE ammps_drug SET dosage='-' WHERE id=1")
        normalize_snapshot(self.database, 'first')
        self.assertEqual([r for r in self.normalized_rows() if r[0]==1][0][4:],
                         (None,None,None,None,'MISSING'))
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE ammps_drug SET dosage='5 MG + 10 MG' WHERE id=1")
        normalize_snapshot(self.database, 'first')
        self.assertEqual([r for r in self.normalized_rows() if r[0]==1][0][4:],
                         (None,None,None,None,'UNRESOLVED'))

    def test_controlled_failure_rolls_back_replacement(self):
        normalize_snapshot(self.database, 'first')
        before = self.normalized_rows()
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('''CREATE TRIGGER fail_normalization BEFORE INSERT ON ammps_active_ingredient_normalized
                WHEN NEW.ammps_drug_id=3 BEGIN SELECT RAISE(ABORT, 'controlled failure'); END''')
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'controlled failure'):
            normalize_snapshot(self.database, 'first')
        self.assertEqual(self.normalized_rows(), before)

    def test_foreign_key_and_source_reimport_lifecycle(self):
        normalize_snapshot(self.database, 'first')
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('PRAGMA foreign_keys=ON')
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute('''INSERT INTO ammps_active_ingredient_normalized
                    (ammps_drug_id, position, ingredient_raw, ingredient_key, strength_status)
                    VALUES (-1, 1, 'A', 'A', 'MISSING')''')
            connection.execute('DELETE FROM ammps_drug WHERE id=1')
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM ammps_active_ingredient_normalized WHERE ammps_drug_id=1').fetchone()[0],0)
            self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_missing_snapshot_and_missing_database_do_not_create_projection(self):
        with self.assertRaisesRegex(ValueError, 'Snapshot not found'):
            normalize_snapshot(self.database, 'absent')
        with self.assertRaises(sqlite3.OperationalError):
            normalize_snapshot(self.database.with_name('absent.sqlite'), 'first')
        self.assertFalse(self.database.with_name('absent.sqlite').exists())


if __name__ == '__main__':
    unittest.main()
