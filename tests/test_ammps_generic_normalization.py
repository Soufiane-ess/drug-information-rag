"""Observed RMMG structures, conservative failures and preservation of prior phases."""

from contextlib import closing
from decimal import localcontext
from pathlib import Path
import sqlite3
import tempfile
import unittest

from drug_data_sync.ammps.generic_normalization import parse_generic_group, normalize_generic_groups
from drug_data_sync.ammps.generic_linking import link_generic_drugs
from drug_data_sync.ammps.importer import create_schema
from drug_data_sync.ammps.normalization import Strength, normalize_snapshot
from drug_data_sync.ammps.form_presentation import normalize_form_presentations
from tests.support.validate_ammps_generic_groups import compare_identity, protected_fingerprints, validate


class GroupParserTests(unittest.TestCase):
    def test_single_ingredient_qualifiers_and_decimal(self):
        r = parse_generic_group('  Bosentan   monohydraté 62,500 MG comprimé pelliculé ')
        self.assertEqual(r.identity_status,'PARSED')
        self.assertEqual(r.ingredients[0].ingredient_raw,'Bosentan   monohydraté')
        self.assertEqual(r.ingredients[0].ingredient_key,'BOSENTAN MONOHYDRATE')
        self.assertEqual(r.ingredients[0].strength,Strength('62.5','MG',strength_status='PARSED'))
        self.assertEqual(r.form.form_normalized,'COMPRIME PELLICULE')
        self.assertEqual(r.form_raw,'comprimé pelliculé')
        with localcontext() as context:
            context.prec=3
            precise = parse_generic_group('A 123456789,123456789 MG COMPRIME')
        self.assertEqual(precise.ingredients[0].strength.strength_value,'123456789.123456789')

    def test_explicit_multi_ingredients_positional_strengths(self):
        r = parse_generic_group('AMOXICILLINE TRIHYDRATEE // ACIDE CLAVULANIQUE 1 G / 125 MG POUDRE ORALE EN SACHETS')
        self.assertEqual(r.identity_status,'PARSED')
        self.assertEqual([(i.position,i.ingredient_key,i.strength.strength_value) for i in r.ingredients],
                         [(1,'AMOXICILLINE TRIHYDRATEE','1'),(2,'ACIDE CLAVULANIQUE','125')])
        self.assertEqual(r.ingredients[0].ingredient_raw,'AMOXICILLINE TRIHYDRATEE ')
        self.assertEqual(r.ingredients[1].ingredient_raw,' ACIDE CLAVULANIQUE')
        r = parse_generic_group('ACIDE ACETYLSALICYLIQUE // THIAMINE // ACIDE ASCORBIQUE 0,5 G / 0,002 G / 0,02 G COMPRIME EFFERVESCENT')
        self.assertEqual([i.strength.strength_value for i in r.ingredients],['0.5','0.002','0.02'])

    def test_explicit_concentrations_percent_and_activity_no_arithmetic(self):
        cases = [
            ('ACICLOVIR 80 MG / ML SUSPENSION BUVABLE',Strength('80','MG','1','ML','PARSED')),
            ('ACIDE ZOLEDRONIQUE 4 MG / 5 ML SOLUTION A DILUER POUR PERFUSION',Strength('4','MG','5','ML','PARSED')),
            ('ENOXAPARINE (SODIQUE) 2000 UI ANTI XA / 0,2 ML SOLUTION INJECTABLE',Strength('2000','UI ANTI XA','0.2','ML','PARSED')),
            ('ACICLOVIR 5% CREME DERMIQUE',Strength('5','%',strength_status='PARSED')),
            ('SPIRAMYCINE 1,5 MUI COMPRIME PELLICULE',Strength('1.5','MUI',strength_status='PARSED')),
            ('FENTANYL 100 µG / 2 ML SOLUTION INJECTABLE',Strength('100','µG','2','ML','PARSED')),
        ]
        for label,expected in cases:
            with self.subTest(label=label):
                r = parse_generic_group(label)
                self.assertEqual(r.identity_status,'PARSED')
                self.assertEqual(r.ingredients[0].strength,expected)

    def test_form_modifiers_typos_and_parenthesized_ingredients_are_retained(self):
        forms = ['COMPRIME','COMPRIME PELLICULE','COMPRIME PELICULLE','COMPRIME A LIBERATION PROLONGEE',
                 'COMPRIME GASTRO-RESISTANT','GELULE A LIBERATION PROLONGEE','SUSPENSION INJECTABLE',
                 'SOLUTION INJECTABLE (IV)','SOLUTION INJECTABLE EN CARTOUCHE']
        keys = set()
        for form in forms:
            r = parse_generic_group("ISOSORBIDE (5-MONONITRATE D') 20 MG "+form)
            self.assertEqual(r.identity_status,'PARSED')
            self.assertEqual(r.ingredients[0].ingredient_key,"ISOSORBIDE (5-MONONITRATE D')")
            self.assertEqual(r.form_raw,form)
            keys.add(r.form.form_key)
        self.assertEqual(len(keys),len(forms))
        self.assertEqual(parse_generic_group('DUTASTERIDE 0,5 MG CAPSULES MOLLES').form.form_normalized,'CAPSULE MOLLE')

    def test_unitless_scalars_keep_safe_components_but_not_a_strength(self):
        for label in ('BUPIVACAINE 0,0025 SOLUTION INJECTABLE','ISOFLURANE 1 LIQUIDE POUR INHALATION'):
            r = parse_generic_group(label)
            self.assertEqual(r.identity_status,'UNRESOLVED')
            self.assertEqual(r.parse_reason,'UNRESOLVED_STRENGTH')
            self.assertTrue(r.form.form_key)
            self.assertEqual(r.ingredients[0].strength,Strength())

    def test_ambiguous_strengths_never_leak_partial_quantities(self):
        cases = [
            'AMOXICILLINE // ACIDE CLAVULANIQUE 100 MG / 12,5 MG / ML POUDRE POUR SUSPENSION BUVABLE',
            'OMEPRAZOLE // BICARBONATE DE SODIUM 20 MG GELULE',
            'ALPHA-AMYLASE 200 UCEIP / ML SIROP',
            'ARGININE (CHLORHYDRATE) 3 G / CUIL SOUPE SOLUTION BUVABLE EN FLACON',
            'PHLOROGLUCINOL ANHYDRE 62,233 MG - 80 MG COMPRIME ENROBE',
            'A // B 1 MG + 2 MG COMPRIME',
        ]
        for label in cases:
            with self.subTest(label=label):
                r=parse_generic_group(label)
                self.assertEqual(r.identity_status,'UNRESOLVED')
                self.assertTrue(r.ingredients)
                self.assertTrue(all(i.strength==Strength() for i in r.ingredients))

    def test_unsupported_or_ambiguous_boundaries_expose_no_partial_identity(self):
        cases = [
            'INSULINE HUMAINE BIOGENETIQUE ISOPHANE BIPHASIQUE 30 / 70 100 UI / ML SUSPENSION INJECTABLE EN CARTOUCHE',
            'AMBROXOL 15 MG / 5 ML 0,3% SIROP',
            'INSULINE GLARGINE 100 U / ML SOLUTION INJECTABLE EN STYLO PREREMPLI DE 3 ML',
            'CHLORURE DE SODIUM // CHLORURE DE POTASSIUM - SOLUTION CONCENTREE ACIDE POUR HEMODIALYSE',
            'A 5 MG POUDRE INCONNUE EN GELULE', 'A 5 MG COMPRIME CARACTERISTIQUE INCONNUE',
            'A / B 5 MG COMPRIME','A + B 5 MG COMPRIME','A // NA 5 MG COMPRIME',
            'A (HYDRATE 5 MG COMPRIME','A) 5 MG COMPRIME','5 MG COMPRIME',
        ]
        for label in cases:
            with self.subTest(label=label):
                r = parse_generic_group(label)
                self.assertEqual(r.identity_status,'UNRESOLVED')
                self.assertEqual(r.ingredients,())
                self.assertEqual(r.form.form_key,None)

    def test_missing_label(self):
        for raw in (None,'','  ','-','NA',' na '):
            r=parse_generic_group(raw)
            self.assertEqual(r.identity_status,'MISSING')
            self.assertEqual(r.ingredients,())


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        directory=tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database=Path(directory.name)/'ammps.sqlite'
        with closing(sqlite3.connect(self.database)) as c,c:
            create_schema(c)
            c.executemany('INSERT INTO ammps_snapshot VALUES (?,?,?)',[('one','date','path'),('other','date','path')])
            c.executemany('''INSERT INTO ammps_generic_group (id,snapshot_id,generic_group) VALUES (?,?,?)''',[
                (1,'one','BOSENTAN MONOHYDRATE 62.5 MG COMPRIME PELLICULE'),
                (2,'one','BUPIVACAINE 0,0025 SOLUTION INJECTABLE'),(3,'one','-'),
                (4,'other','A 5 MG COMPRIME')])
            c.executemany('''INSERT INTO ammps_drug
                (id,snapshot_id,name,active_ingredient,dosage,forme,presentation,epi) VALUES (?,?,?,?,?,?,?,?)''',[
                (1,'one','TEST','BOSENTAN MONOHYDRATE','62.5 MG','COMPRIME PELLICULE','BOITE DE 30','LAB'),
                (2,'other','OTHER','A','5 MG','COMPRIME','BOITE DE 30','LAB')])
            c.executemany('''INSERT INTO ammps_generic_drug
                (id,generic_group_id,pharmaceutical_specialty,epi) VALUES (?,?,?,?)''',[
                (1,1,'TEST 62.5 MG COMPRIME PELLICULE BOITE DE 30','LAB'),
                (2,4,'OTHER 5 MG COMPRIME BOITE DE 30','LAB')])
        for snapshot in ('one','other'):
            normalize_snapshot(self.database,snapshot)
            normalize_form_presentations(self.database,snapshot)
            link_generic_drugs(self.database,snapshot)

    def rows(self):
        with closing(sqlite3.connect(self.database)) as c:
            return (c.execute('SELECT * FROM ammps_generic_group_normalized ORDER BY ammps_generic_group_id').fetchall(),
                    c.execute('SELECT * FROM ammps_generic_group_ingredient_normalized ORDER BY ammps_generic_group_id,position').fetchall())

    def test_rerun_isolation_and_all_existing_tables_preserved(self):
        before=protected_fingerprints(self.database)
        normalize_generic_groups(self.database,'other')
        other=self.rows()
        result=normalize_generic_groups(self.database,'one')
        self.assertEqual(tuple(result),(3,2,1,1,1))
        rows=self.rows()
        self.assertEqual(rows[0][-1],other[0][0])
        self.assertEqual(rows[1][-1],other[1][0])
        self.assertEqual(normalize_generic_groups(self.database,'one'),result)
        self.assertEqual(self.rows(),rows)
        self.assertEqual(protected_fingerprints(self.database),before)
        report=validate(self.database,'one')
        self.assertEqual(report['group_projection_mismatches'],0)
        self.assertEqual(report['ingredient_projection_mismatches'],0)
        self.assertEqual(report['foreign_key_violations'],[])
        self.assertEqual(report['comparison_counts']['complete'],dict(AGREES=1,DISAGREES=0,NOT_COMPARABLE=0))
        with closing(sqlite3.connect(self.database)) as c:
            self.assertEqual(c.execute("SELECT typeof(strength_value) FROM ammps_generic_group_ingredient_normalized WHERE ammps_generic_group_id=1").fetchone()[0],'text')

    def test_source_updates_clear_stale_projection_only(self):
        normalize_generic_groups(self.database,'one')
        for label,status in [(None,'MISSING'),('A 5 MG INCONNU','UNRESOLVED'),('A // B 1 MG / 2 MG COMPRIME','PARSED')]:
            with closing(sqlite3.connect(self.database)) as c,c:
                c.execute('UPDATE ammps_generic_group SET generic_group=? WHERE id=1',(label,))
            before=protected_fingerprints(self.database)
            normalize_generic_groups(self.database,'one')
            root,child=self.rows()
            self.assertEqual(root[0][-2],status)
            self.assertEqual(sum(r[0]==1 for r in child),2 if status=='PARSED' else 0)
            self.assertEqual(protected_fingerprints(self.database),before)

    def test_controlled_failure_rolls_back_both_tables(self):
        normalize_generic_groups(self.database,'one')
        before=self.rows(),protected_fingerprints(self.database)
        with closing(sqlite3.connect(self.database)) as c,c:
            c.execute('''CREATE TRIGGER fail_group BEFORE INSERT ON ammps_generic_group_ingredient_normalized
                WHEN NEW.ammps_generic_group_id=2 BEGIN SELECT RAISE(ABORT,'controlled failure'); END''')
        with self.assertRaisesRegex(sqlite3.IntegrityError,'controlled failure'):
            normalize_generic_groups(self.database,'one')
        self.assertEqual((self.rows(),protected_fingerprints(self.database)),before)

    def test_fk_checks_and_cascade(self):
        normalize_generic_groups(self.database,'one')
        with closing(sqlite3.connect(self.database)) as c:
            c.execute('PRAGMA foreign_keys=ON')
            with self.assertRaises(sqlite3.IntegrityError):
                c.execute("INSERT INTO ammps_generic_group_normalized VALUES (999,NULL,NULL,NULL,NULL,'MISSING','MISSING_LABEL')")
            c.rollback()
            with c:
                c.execute('DELETE FROM ammps_generic_drug_link WHERE ammps_generic_drug_id=1')
                c.execute('DELETE FROM ammps_generic_drug WHERE id=1')
                c.execute('DELETE FROM ammps_generic_group WHERE id=1')
            self.assertEqual(c.execute('SELECT COUNT(*) FROM ammps_generic_group_ingredient_normalized WHERE ammps_generic_group_id=1').fetchone()[0],0)
            self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(),[])

    def test_unknown_snapshot_missing_database_and_validator_mismatch(self):
        with self.assertRaisesRegex(ValueError,'Snapshot not found'):
            normalize_generic_groups(self.database,'missing')
        missing=self.database.parent/'missing.sqlite'
        with self.assertRaises(sqlite3.OperationalError):
            normalize_generic_groups(missing,'one')
        self.assertFalse(missing.exists())
        normalize_generic_groups(self.database,'one')
        with closing(sqlite3.connect(self.database)) as c,c:
            c.execute("UPDATE ammps_generic_group_ingredient_normalized SET strength_value='123' WHERE ammps_generic_group_id=1")
        self.assertEqual(validate(self.database,'one')['ingredient_projection_mismatches'],1)


class AgreementTests(unittest.TestCase):
    def test_strict_strengths_order_qualifiers_and_existing_form_aliases(self):
        first=dict(position=1,ingredient_key='A (HYDRATE)',strength_status='PARSED',strength_value='5',
                   strength_unit='µg',strength_basis_value=None,strength_basis_unit=None)
        second=dict(first,position=2,ingredient_key='B',strength_value='10')
        plural=dict(form_key='COMPRIMES PELLICULES',form_normalized='COMPRIME PELLICULE')
        singular=dict(form_key='COMPRIME PELLICULE',form_normalized='COMPRIME PELLICULE')
        equal=compare_identity(plural,[first,second],singular,[first,second])
        self.assertTrue(all(status=='AGREES' for status in equal.values()))
        case_unit=compare_identity(plural,[first],singular,[dict(first,strength_unit='µG')])
        self.assertEqual(case_unit['strengths'],'DISAGREES')
        self.assertEqual(case_unit['complete'],'DISAGREES')
        reversed_amounts=compare_identity(plural,[first,second],singular,
            [dict(first,strength_value='10'),dict(second,strength_value='5')])
        self.assertEqual(reversed_amounts['ingredients'],'AGREES')
        self.assertEqual(reversed_amounts['strengths'],'DISAGREES')
        self.assertEqual(compare_identity(plural,[first],singular,[dict(first,ingredient_key='A')])['ingredients'],'DISAGREES')

    def test_unresolved_strengths_do_not_count_as_null_equals_null_agreement(self):
        child=dict(position=1,ingredient_key='A',strength_status='UNRESOLVED',strength_value=None,
                   strength_unit=None,strength_basis_value=None,strength_basis_unit=None)
        form=dict(form_key='COMPRIME',form_normalized='COMPRIME')
        self.assertEqual(compare_identity(form,[child],form,[child]),
                         dict(ingredients='AGREES',strengths='NOT_COMPARABLE',forms='AGREES',complete='NOT_COMPARABLE'))
        different=dict(child,ingredient_key='A HYDRATE')
        self.assertEqual(compare_identity(form,[child],form,[different])['ingredients'],'DISAGREES')
        self.assertEqual(compare_identity(None,[],form,[child])['complete'],'NOT_COMPARABLE')


if __name__=='__main__':
    unittest.main()
