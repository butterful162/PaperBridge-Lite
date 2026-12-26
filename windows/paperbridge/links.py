"""Rebind original PDF links to moved glyphs and local reference annex pages."""
from __future__ import annotations
from pathlib import Path
import re
import pymupdf

def clean_link(doc,link):
    row={k:list(v) if isinstance(v,(pymupdf.Rect,pymupdf.Point)) else v for k,v in link.items()}
    row['appearance']={k:doc.xref_get_key(link['xref'],k) for k in ('Border','BS','C','H')}
    return row

def source_manifest(doc,pages):
    main={p-1 for p in pages};annex=set()
    for p in main:
        for link in doc[p].get_links():
            if link['kind'] in (pymupdf.LINK_GOTO,pymupdf.LINK_NAMED) and isinstance(link.get('page'),int) and link['page']>=0:
                if link['page'] not in main:annex.add(link['page'])
            elif link['kind']!=pymupdf.LINK_URI:raise ValueError('Unresolved/unsupported source link; do not silently drop it')
    # Bibliography annex links may themselves refer to other original pages.
    done=set()
    while annex-done:
        p=min(annex-done);done.add(p)
        for l in doc[p].get_links():
            if l['kind'] in (pymupdf.LINK_GOTO,pymupdf.LINK_NAMED) and l.get('page',-1)>=0 and l['page'] not in main:annex.add(l['page'])
            elif l['kind'] not in (pymupdf.LINK_GOTO,pymupdf.LINK_NAMED,pymupdf.LINK_URI):raise ValueError('Unsupported annex link')
    return {'pages':{str(p+1):[clean_link(doc,l) for l in doc[p].get_links()] for p in main},'annex_source_page_indices':sorted(annex),
            'policy':'Untranslated original destination pages appended; no remote absolute-file dependency or dead named destinations'}

def moved_rectangles(link,proof,translated_page):
    if link['kind']==pymupdf.LINK_URI:
        matches=translated_page.search_for(link['uri'])
        if not matches:raise ValueError('URI visible text not traceable: '+link['uri'])
        return matches,{'method':'unchanged_URI_text_search','anchor':link['uri']}
    rect=pymupdf.Rect(link['from']);glyphs=[g for row in proof['actual'].values() for g in row['protected_glyph_lineage']]
    selected=[g for g in glyphs if rect.x0-.05<=(g['original'][0]+g['original'][2])/2<=rect.x1+.05 and rect.y0-.05<=(g['original'][1]+g['original'][3])/2<=rect.y1+.05]
    if not selected:raise ValueError('No protected-glyph lineage for citation link')
    # A source click region can split into several target lines. Keep each
    # separate clickable region and the same destination, never span neighbors.
    groups=[]
    for g in selected:
        b=pymupdf.Rect(g['placed']);cy=(b.y0+b.y1)/2
        match=next((a for a in groups if abs(a['cy']-cy)<=max(b.height,a['rect'].height)*.6),None)
        if match:match['rect']|=b;match['glyphs'].append(g)
        else:groups.append({'rect':b,'cy':cy,'glyphs':[g]})
    output=[]
    for group in groups:
        old=pymupdf.Rect(group['glyphs'][0]['original'])
        for g in group['glyphs'][1:]:old|=pymupdf.Rect(g['original'])
        b=group['rect'];scale=sum(g['font_scale'] for g in group['glyphs'])/len(group['glyphs'])
        # Preserve the original source padding around the selected characters.
        new=pymupdf.Rect(b.x0+(rect.x0-old.x0)*scale,b.y0+(rect.y0-old.y0)*scale,b.x1+(rect.x1-old.x1)*scale,b.y1+(rect.y1-old.y1)*scale)
        if new.is_empty or not translated_page.rect.contains(new):raise ValueError('Moved link rectangle unsafe')
        output.append(new)
    return output,{'method':'protected_original_glyph_lineage','source_glyph_text':''.join(g['unicode'] or '' for g in selected),'source_glyphs':selected}

def insert_preserved_link(page,link,rect,page_map):
    if link['kind']==pymupdf.LINK_URI:definition={'kind':pymupdf.LINK_URI,'from':rect,'uri':link['uri']}
    else:
        if link.get('page') not in page_map:raise ValueError('Missing original link destination page')
        definition={'kind':pymupdf.LINK_GOTO,'from':rect,'page':page_map[link['page']],'to':pymupdf.Point(link['to']),'zoom':link.get('zoom',0)}
    doc=page.parent;before=doc.xref_length();page.insert_link(definition)
    if doc.xref_length()!=before+1:raise ValueError('Unexpected link object allocation')
    xref=before
    for key,(kind,value) in link['appearance'].items():
        if kind=='xref':raise ValueError('Indirect source link appearance requires object grafting')
        doc.xref_set_key(xref,key,value if kind!='null' else 'null')
    return xref

def verify_links(doc,manifest,mappings,page_map):
    evidence=[]
    for item in mappings:
        p=doc[item['output_page']];live=p.get_links()
        for rect in item['rectangles']:
            found=[l for l in live if abs(l['from'].x0-rect[0])<.01 and abs(l['from'].y0-rect[1])<.01 and abs(l['from'].x1-rect[2])<.01 and abs(l['from'].y1-rect[3])<.01]
            if len(found)!=1:raise ValueError('Missing/duplicate serialized link annotation')
            link=found[0];source=item['source']
            if source['kind']==pymupdf.LINK_URI:
                if link.get('uri')!=source['uri']:raise ValueError('URI changed')
            elif link.get('page')!=page_map[source['page']] or max(abs(a-b) for a,b in zip(link['to'],source['to']))>.01:raise ValueError('Citation destination changed')
            for key,value in source['appearance'].items():
                if doc.xref_get_key(link['xref'],key)!=tuple(value):raise ValueError('Original link border/color/highlight not preserved: '+key)
        evidence.append({'source_xref':item['source']['xref'],'output_page':item['output_page'],'rectangles':item['rectangles'],'destination_preserved':True,'appearance_preserved':True,'anchor_method':item['anchor_method']})
    return evidence
