"""Check bounded MEDIS-33 drafts/PNGs and write a compact technical report."""

from drug_data_sync.bdpm.rcp_ema_qualification import EmaDocument, catalogue_documents
from drug_data_sync.bdpm.rcp_sections import Text, Heading


def check_shared_projection(documents: list[EmaDocument], qualification: dict, name: str) -> list[str]:
    expected_cis=[d['cis'] for d in catalogue_documents(qualification)]
    if [d.cis for d in documents]!=expected_cis:
        raise ValueError('Catalogue CIS projection mismatch: '+name)
    if not documents or any(d.sections!=documents[0].sections for d in documents[1:]):
        raise ValueError('Shared PDF sections diverge between CIS: '+name)
    if any(span['kind']=='notice' for span in qualification['spans']) and not any(
            s.number is None and s.title=='Notice' for s in documents[0].sections):
        raise ValueError('Notice context missing: '+name)
    if name=='hyrimoz':
        notice_spans=[span for span in qualification['spans'] if span['kind']=='notice']
        if not any(any(line['page']==193 for line in qualification['source_lines'][span['start']:span['end']])
                   for span in notice_spans):
            raise ValueError('Hyrimoz page 193 Notice context missing')
        notice_text=' '.join(c.text for s in documents[0].sections if s.title=='Notice'
                             for c in s.content if isinstance(c,(Text,Heading)))
        if 'seringue' not in notice_text.lower() or '193' not in notice_text:
            raise ValueError('Hyrimoz Notice literal probes missing')
    return expected_cis


def tremfya_continuity(doc: EmaDocument, diagnostics: list[dict]) -> str:
    for section in doc.sections:
        contents=section.content
        for i,content in enumerate(contents):
            if not isinstance(content,Text) or '45 mg,' not in content.text:
                continue
            if '45 mg, administrée' in content.text:
                return 'contiguous'
            if i+2>=len(contents):
                continue
            page_number,following=contents[i+1:i+3]
            if (content.text.endswith('45 mg,')
                    and isinstance(page_number,Text) and page_number.text.isdigit()
                    and isinstance(following,Text) and following.text.startswith('administrée')
                    and any(d['code']=='page_number_candidate' and d.get('text','').strip()==page_number.text
                            and d['blocking'] for d in diagnostics)):
                return 'separated_by_retained_page_number_review_required'
    raise ValueError('Tremfya dose/condition continuity probe missing or contaminated')
