"""Consolidate MEDIS-35 evidence, flag suspect boundaries; never change qualification."""
from __future__ import annotations
import unicodedata



def boundary_findings(qualification: dict) -> list[dict]:
    findings=[]
    for unit in qualification.get('spans', qualification.get('units', [])):
        if unit['kind']!='rcp':continue
        line=qualification['source_lines'][unit['start']]
        text=''.join(c for c in unicodedata.normalize('NFKD',line['text']) if not unicodedata.combining(c))
        text=' '.join(text.casefold().split())
        title='resume des caracteristiques du produit'
        if title in text and text!=title:
            findings.append(dict(code='suspect_reference_as_boundary',status='review_required',
                unit_id=unit.get('unit_id', 'source-span-'+str(unit['start'])),page=line['page'],native_line=line['native_line'],
                source_text=line['text'],message='Titre RCP inclus dans une phrase : frontière candidate à vérifier, aucune requalification automatique.'))
    return findings
