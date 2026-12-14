"""Real AMMPS patterns, conservative boundaries and isolated projection writes."""

from contextlib import closing
from decimal import localcontext
from pathlib import Path
import sqlite3
import tempfile
import unittest

from drug_data_sync.ammps.form_presentation import (
    FORM_ALIASES, Form, Presentation, normalize_form, normalize_form_presentations,
    parse_presentation,
)
from drug_data_sync.ammps.importer import create_schema
from drug_data_sync.ammps.normalization import normalize_snapshot
from tests.support.validate_ammps_normalization import source_fingerprints
from tests.support.validate_ammps_form_presentation import validate


class FormTests(unittest.TestCase):
    def test_baseline_comparison_and_missing_values(self):
        self.assertEqual(normalize_form('  comprimé   pelliculé '), Form('COMPRIME PELLICULE', 'COMPRIME PELLICULE'))
        self.assertEqual(normalize_form('solution d’injection‐test'), Form("SOLUTION D'INJECTION-TEST", None))
        for value in (None, '', ' ', '-', 'NA', ' na '):
            self.assertEqual(normalize_form(value), Form())

    def test_every_explicit_alias_and_canonical_target(self):
        expected = {
            'COMPRIMES': 'COMPRIME', 'GELULES': 'GELULE',
            'COMPRIMES PELLICULES': 'COMPRIME PELLICULE',
            'COMPRIMES ENROBES': 'COMPRIME ENROBE',
            'COMPRIMES SECABLES': 'COMPRIME SECABLE',
            'COMPRIMES PELLICULES SECABLES': 'COMPRIME PELLICULE SECABLE',
            'COMPRIMES PELLICULES A LIBERATION PROLONGEE': 'COMPRIME PELLICULE A LIBERATION PROLONGEE',
            'CAPSULES MOLLES': 'CAPSULE MOLLE',
        }
        self.assertEqual(FORM_ALIASES, expected)
        for raw, canonical in expected.items():
            with self.subTest(raw=raw):
                self.assertEqual(normalize_form(raw), Form(raw, canonical))
                self.assertEqual(normalize_form(canonical), Form(canonical, canonical))
        self.assertEqual(normalize_form('COMPRIMÉS PELLICULÉS').form_normalized, 'COMPRIME PELLICULE')

    def test_meaningful_distinctions_are_preserved(self):
        values = ['COMPRIME', 'COMPRIME PELLICULE', 'COMPRIME SECABLE',
                  'COMPRIME EFFERVESCENT', 'COMPRIME DISPERSIBLE',
                  'COMPRIME A LIBERATION MODIFIEE', 'COMPRIME A LIBERATION PROLONGEE',
                  'COMPRIME GASTRO-RESISTANT', 'COMPRIME LP', 'COMPRIME LM',
                  'SOLUTION INJECTABLE', 'SUSPENSION INJECTABLE', 'EMULSION INJECTABLE',
                  'SOLUTION POUR PERFUSION', 'SOLUTION INJECTABLE (IV)',
                  'INJECTABLE', 'SOLUTE INJECTABLE', 'POUDRE POUR SOLUTION INJECTABLE']
        self.assertEqual(len({normalize_form(v).form_key for v in values}), len(values))
        self.assertEqual(normalize_form('INJECTABLE'), Form('INJECTABLE', None))
        self.assertEqual(normalize_form('COMPRIMES A LIBERATION PROLONGEE').form_normalized, None)


class PresentationTests(unittest.TestCase):
    def test_box_contents_do_not_infer_a_form_or_container(self):
        self.assertEqual(parse_presentation('BOITE DE 30'),
                         Presentation(box_count=1, content_count=30, presentation_status='PARSED'))
        self.assertEqual(parse_presentation('Boîte de 28 comprimés pelliculés.'),
                         Presentation(box_count=1, content_count=28,
                                      content_type='COMPRIMES PELLICULES', presentation_status='PARSED'))
        self.assertEqual(parse_presentation('BOITE DE 30 GELULES').content_type, 'GELULES')

    def test_box_container_and_quantities(self):
        self.assertEqual(parse_presentation("BOITE D’UN FLACON"),
                         Presentation(box_count=1, container_type='FLACON', container_count=1, presentation_status='PARSED'))
        self.assertEqual(parse_presentation('BOITE DE 10 AMPOULES DE 5 ML'),
                         Presentation(box_count=1, container_type='AMPOULES', container_count=10,
                                      volume_value='5', volume_unit='ML', presentation_status='PARSED'))
        self.assertEqual(parse_presentation("BOITE D'UN FLACON DE 120 GELULES"),
                         Presentation(box_count=1, container_type='FLACON', container_count=1,
                                      content_count=120, content_type='GELULES', presentation_status='PARSED'))
        # No multiplication into total volume/count and no conversion to ML.
        self.assertEqual(parse_presentation('BIDON DE 5 L').volume_unit, 'L')
        self.assertEqual(parse_presentation('POCHE DE 2 LITRES').volume_unit, 'LITRES')

    def test_explicit_mass_and_exact_decimal_volume(self):
        self.assertEqual(parse_presentation('TUBE DE 30 G'),
                         Presentation(container_type='TUBE', container_count=1,
                                      mass_value='30', mass_unit='G', presentation_status='PARSED'))
        self.assertEqual(parse_presentation('BOITE DE 1 FLACON DE 100 MG').mass_value, '100')
        self.assertEqual(parse_presentation('FLACON DE 0,500 ML').volume_value, '0.5')
        with localcontext() as context:
            context.prec = 3
            result = parse_presentation('FLACON DE 123456789,123456789 ML')
        self.assertEqual(result.volume_value, '123456789.123456789')

    def test_device_and_container_qualifiers_are_kept(self):
        cases = ['BOITE DE 2 SERINGUES PRE-REMPLIES DE 0,5 ML',
                 'BOITE DE 2 SERINGUES PREREMPLIES SECURISEES',
                 'BOITE DE 5 STYLOS PRE-REMPLIS DE 3 ML',
                 'FLACON MONODOSE DE 15 ML', 'FLACON COMPTE - GOUTTES DE 5 ML',
                 'BOITE DE 10 AMPOULES BUVABLES']
        for value in cases:
            with self.subTest(value=value):
                result = parse_presentation(value)
                self.assertEqual(result.presentation_status, 'PARSED')
                self.assertIn(result.container_type, value)
        self.assertEqual(parse_presentation('SERINGUE PRE-REMPLIE DE .5 ML').volume_value, '0.5')

    def test_missing_and_unsupported_are_all_or_none(self):
        for value in (None, '', ' ', '-', 'NA'):
            self.assertEqual(parse_presentation(value), Presentation(presentation_status='MISSING'))
        cases = [
            'BOITE DE 30 GELULES + UN INHALATEUR.',
            'BOITE DE 1 FLACON ET 1 AMPOULE DE SOLVANT',
            'BOITE DE 1 FLACON DE 20 ML ET 1 SERINGUE DE 10 ML',
            'FLACON DE 500 ML CARTON DE 12',
            'BOITE DE 1 FLACON EN VERRE DE 3 ML AVEC PIPETTE COMPTE-GOUTTE EN VERRE (UN EXTRAIT ALLERGENIQUE/BOITE)',
            "BOITE D'UNE SERINGUE PRE-REMPLIE ET 2 AIGUILLES",
            'BOITE DE 10 FL', 'BOITE UNITAIRE', 'BOITES DE 30',
            'FLACON DE 30', "BOITE D'UN FLACON DE 30", 'FLACON DE 100 MG / 16,7 ML',
            'FLACON DE 36 ML A 50 MG COMPORTANT DE LYOPHYLISAT',
            'BOITE DE 1 FLACON DE 20 ML + SERINGUE DE 10 ML',
            'BOITE DE 1 FLACON DE POUDRE ET 1 FLACON DE SOLVANT',
            'BOITE DE 1 FLACON DE 40 ML DE SOLUTION',
            'BOITE DE 2 POCHES DE 100 ML A 3 COMPARTIMENTS',
            'GOUTTES 30 ML', 'FLACON DE 0 ML', 'BOITE DE 0',
            'BOITE DE 30 COMPRIMES A LIBERATION PROLONGEE',
        ]
        for value in cases:
            with self.subTest(value=value):
                self.assertEqual(parse_presentation(value), Presentation())

    def test_packaging_is_not_a_strength_basis(self):
        result = parse_presentation('BOITE DE 1 FLACON DE 40 ML')
        self.assertEqual(result.volume_value, '40')
        self.assertEqual(result.mass_value, None)
        self.assertNotIn('strength_value', result._fields)


class ProjectionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / 'ammps.sqlite'
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('PRAGMA foreign_keys=ON')
            create_schema(connection)
            connection.executemany('INSERT INTO ammps_snapshot VALUES (?,?,?)',
                                   [('first','date','path'),('other','date','other')])
            connection.executemany('''INSERT INTO ammps_drug
                (id,snapshot_id,active_ingredient,dosage,forme,presentation) VALUES (?,?,?,?,?,?)''', [
                (1,'first','A','5 MG','COMPRIMÉS PELLICULÉS','BOITE DE 28'),
                (2,'first','B','100 MG / 5 ML','SOLUTION INJECTABLE','FLACON DE 5 ML'),
                (3,'first','A // B','1 MG + 2 MG','-','BOITE DE 30 GELULES + UN INHALATEUR.'),
                (4,'first','A','-','GELULES','-'),
                (5,'other','C','10 MG','COMPRIME','BOITE DE 30')])
        normalize_snapshot(self.database, 'first')
        normalize_snapshot(self.database, 'other')

    def rows(self, table):
        order = 'ammps_drug_id, position' if table=='ammps_active_ingredient_normalized' else 'ammps_drug_id'
        with closing(sqlite3.connect(self.database)) as connection:
            return connection.execute(f'SELECT * FROM {table} ORDER BY {order}').fetchall()

    def protected(self):
        return source_fingerprints(self.database), self.rows('ammps_active_ingredient_normalized')

    def test_isolated_persistence_and_deterministic_rerun(self):
        before = self.protected()
        result = normalize_form_presentations(self.database, 'first')
        self.assertEqual(tuple(result), (4,2,2,1,1))
        forms = self.rows('ammps_drug_form_normalized')
        presentations = self.rows('ammps_drug_presentation_normalized')
        self.assertEqual(forms[0], (1,'COMPRIMES PELLICULES','COMPRIME PELLICULE'))
        self.assertEqual(forms[1], (2,'SOLUTION INJECTABLE',None))
        self.assertEqual(forms[2], (3,None,None))
        self.assertEqual(presentations[0], (1,1,None,None,28,None,None,None,None,None,'PARSED'))
        self.assertEqual(presentations[2], (3,*Presentation()))
        self.assertEqual(normalize_form_presentations(self.database,'first'),result)
        self.assertEqual(self.rows('ammps_drug_form_normalized'),forms)
        self.assertEqual(self.rows('ammps_drug_presentation_normalized'),presentations)
        self.assertEqual(self.protected(),before)

    def test_other_snapshot_preserved_and_stale_fields_cleared(self):
        normalize_form_presentations(self.database,'other')
        other = self.rows('ammps_drug_presentation_normalized')
        normalize_form_presentations(self.database,'first')
        self.assertEqual([r for r in self.rows('ammps_drug_presentation_normalized') if r[0]==5],other)
        for value,status in [(None,'MISSING'),('BOITE DE 1 FLACON ET 1 AMPOULE DE SOLVANT','UNRESOLVED')]:
            with closing(sqlite3.connect(self.database)) as connection, connection:
                connection.execute('UPDATE ammps_drug SET forme=NULL,presentation=? WHERE id=2',(value,))
            normalize_form_presentations(self.database,'first')
            self.assertEqual(self.rows('ammps_drug_form_normalized')[1],(2,None,None))
            self.assertEqual(self.rows('ammps_drug_presentation_normalized')[1],(2,*Presentation(presentation_status=status)))
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE ammps_drug SET forme='COMPRIMES',presentation='TUBE DE 30 G' WHERE id=2")
        normalize_form_presentations(self.database,'first')
        self.assertEqual(self.rows('ammps_drug_form_normalized')[1],(2,'COMPRIMES','COMPRIME'))
        self.assertEqual(self.rows('ammps_drug_presentation_normalized')[1][8:10],('30','G'))

    def test_controlled_failure_rolls_back_both_projections(self):
        normalize_form_presentations(self.database,'first')
        forms = self.rows('ammps_drug_form_normalized')
        packs = self.rows('ammps_drug_presentation_normalized')
        before = self.protected()
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('''CREATE TRIGGER fail_pack BEFORE INSERT ON ammps_drug_presentation_normalized
                WHEN NEW.ammps_drug_id=2 BEGIN SELECT RAISE(ABORT,'controlled failure'); END''')
        with self.assertRaisesRegex(sqlite3.IntegrityError,'controlled failure'):
            normalize_form_presentations(self.database,'first')
        self.assertEqual(self.rows('ammps_drug_form_normalized'),forms)
        self.assertEqual(self.rows('ammps_drug_presentation_normalized'),packs)
        self.assertEqual(self.protected(),before)

    def test_validator_compares_stored_forms_and_presentations(self):
        normalize_form_presentations(self.database,'first')
        before = self.protected()
        report = validate(self.database,'first')
        self.assertEqual(report['form_projection_mismatches'],0)
        self.assertEqual(report['presentation_projection_mismatches'],0)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE ammps_drug_form_normalized SET form_normalized='WRONG' WHERE ammps_drug_id=1")
            connection.execute('UPDATE ammps_drug_presentation_normalized SET content_count=99 WHERE ammps_drug_id=1')
        report = validate(self.database,'first')
        self.assertEqual(report['form_projection_mismatches'],1)
        self.assertEqual(report['presentation_projection_mismatches'],1)
        self.assertEqual(self.protected(),before)

    def test_foreign_keys_cascade_and_unparsed_fields_constraint(self):
        normalize_form_presentations(self.database,'first')
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute('PRAGMA foreign_keys=ON')
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute('INSERT INTO ammps_drug_form_normalized VALUES (-1, NULL, NULL)')
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("UPDATE ammps_drug_presentation_normalized SET volume_value='5', volume_unit='ML' WHERE presentation_status='UNRESOLVED'")
            connection.execute('DELETE FROM ammps_drug WHERE id=1')
            for table in ('ammps_drug_form_normalized','ammps_drug_presentation_normalized'):
                self.assertEqual(connection.execute(f'SELECT COUNT(*) FROM {table} WHERE ammps_drug_id=1').fetchone()[0],0)
            self.assertEqual(connection.execute('PRAGMA foreign_key_check').fetchall(),[])

    def test_missing_database_or_snapshot(self):
        with self.assertRaises(ValueError): normalize_form_presentations(self.database,'absent')
        missing = self.database.with_name('absent.sqlite')
        with self.assertRaises(sqlite3.OperationalError): normalize_form_presentations(missing,'first')
        self.assertFalse(missing.exists())


if __name__ == '__main__':
    unittest.main()
