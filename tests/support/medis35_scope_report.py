"""Read-only attribution of MEDIS-35 order diagnostics to extraction scopes."""
from __future__ import annotations

from pathlib import Path

import pymupdf

from drug_data_sync.bdpm.rcp_ema_pdf import open_ema_pdf
from drug_data_sync.bdpm.rcp_ema_sections import _box, _visible, _order_position




def previous_control_lines(old: dict, catalog: Path) -> dict[int,int | None]:
    """Reconstruct v7 control inputs; never reuse an old artifact as a new extraction."""
    q=old['manifest']['qualification'];source=q['source_lines']
    excluded={i['source_index'] for i in old['diagnostics'] if i['code'] in {'figure_content_excluded','page_number_excluded'}}
    orders={i['source_index'] for i in old['diagnostics'] if i['code']=='native_order_review'}
    owners={i:n for n,s in enumerate(q['spans']) for i in range(s['start'],s['end'])}
    cursor=0;result={}
    with open_ema_pdf(catalog,q['raw_sha256']) as reader:
        for view in reader:
            grouped={};previous={}
            for f in view['fragments']:grouped.setdefault((f['block_index'],f.get('line_index',-1)),[]).append(f)
            for fs in grouped.values():
                index=cursor;cursor+=1
                if source[index]['text']!=''.join(f.get('text','') for f in fs):raise ValueError('Native source mismatch')
                if index in excluded:continue
                visible=[f for f in fs if _visible(f)]
                if not visible:continue
                if any(c['page']==view['page'] and all(pymupdf.Rect(c['bbox']).contains(_box(f)) for f in visible)
                       for c in old['captures']):continue
                text=[f for f in visible if f['kind']=='text']
                if not text:continue
                y=_order_position(text)
                if y is None:continue
                owner=owners[index]
                if index in orders:
                    prior=previous.get(owner)
                    if prior is None or not y<prior[1]-5:raise ValueError('Cannot reproduce historical order diagnostic')
                    result[index]=prior[0]
                previous[owner]=(index,y)
            if not grouped:cursor+=1
    if set(result)!=orders:raise ValueError('Incomplete historical diagnostic attribution')
    return result


def categories(artifact: dict) -> dict[int,str]:
    result={i:'table' for c in artifact['captures'] for i in c['source_indices']}
    for issue in artifact['diagnostics']:
        index=issue.get('source_index')
        if index is None:continue
        if issue['code']=='figure_content_excluded':result[index]='figure'
        if issue['code']=='administrative_content':result[index]='administrative'
        if issue['code']=='table_text_fallback':result[index]='table_fallback'
    return result
