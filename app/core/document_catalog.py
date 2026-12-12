"""Version completeness and visibility rules shared by indexing and retrieval."""
from collections import defaultdict
import json
import hashlib

SCHEMA = "smart-v3"


def scope_metadata(meta):
    meta=meta or {}
    return meta.get("knowledge_base_id") or "default", meta.get("folder") or ""


def metadata_matches(meta,filters):
    for key,op,val in filters:
        value=scope_metadata(meta)[0] if key=="knowledge_base_id" else scope_metadata(meta)[1] if key=="folder" else meta.get(key)
        if value is None:return False
        try:
            if not (value>=val if op=="gte" else value<=val if op=="lte" else value==val):return False
        except TypeError:return False
    return True


def catalog_key(meta):
    meta=meta or {}
    if meta.get("chunking_schema")==SCHEMA:return meta.get("document_id")
    return "legacy-"+hashlib.sha256(json.dumps([*scope_metadata(meta),meta.get("document_id"),meta.get("source_file","Unknown")],ensure_ascii=False).encode()).hexdigest()


def scoped_identity(identity,base="default",folder="",sync_id=""):
    if base=="default" and not folder and not sync_id:return dict(identity)
    prefix=json.dumps([base,folder,sync_id],ensure_ascii=False,separators=(",",":"))
    return {**identity, **{k:hashlib.sha256((prefix+"\0"+identity[k]).encode()).hexdigest() for k in ("document_id","document_family")}}



def groups_from_metadata(rows):
    groups = defaultdict(list)
    for rid, meta in rows:
        meta = meta or {}
        if meta.get("chunking_schema") == SCHEMA:
            groups[meta.get("document_id")].append((rid,meta))
    return groups


def complete_group(group):
    if not group:
        return False
    first=group[0][1]
    total=first.get("chunk_total")
    if not isinstance(total,int) or total<1 or len(group)!=total:
        return False
    required=("document_id","document_family","content_hash","document_version","chunk_total","indexed_at","ingestion_attempt")
    if any(first.get(k) is None for k in required):
        return False
    if any(any(meta.get(k)!=first[k] for k in required) for _,meta in group):
        return False
    return {meta.get("chunk_index") for _,meta in group}==set(range(total))


def complete_groups(rows):
    result={}
    for doc_id,group in groups_from_metadata(rows).items():
        attempts=defaultdict(list)
        for rid,meta in group:
            attempts[meta.get("ingestion_attempt","legacy")].append((rid,meta))
        valid=[part for part in attempts.values() if complete_group(part)]
        if valid:
            result[doc_id]=max(valid,key=lambda part:(part[0][1].get("indexed_at",""),part[0][0]))
    return result


def latest_groups(complete):
    latest={}
    for doc_id,group in complete.items():
        meta=group[0][1]
        family=meta["document_family"]
        key=(meta["document_version"], doc_id)
        if family not in latest or key>latest[family][0]:
            latest[family]=(key,doc_id)
    return {value[1] for value in latest.values()}


def visible_ids(rows, historical=False):
    complete=complete_groups(rows)
    current=set(complete) if historical else latest_groups(complete)
    chosen_ids={rid for doc_id in current for rid,_ in complete[doc_id]}
    eligible=set()
    for rid,meta in rows:
        meta=meta or {}
        doc_id=meta.get("document_id")
        if meta.get("chunking_schema")==SCHEMA:
            if rid in chosen_ids:eligible.add(rid)
        elif doc_id not in complete:
            # Pre-v3 records stay queryable except an exact migrated document
            # whose complete managed replacement is available.
            eligible.add(rid)
    return eligible


def decode_list(meta,key):
    try:
        values=json.loads(meta.get(key,"[]"))
        return values if isinstance(values,list) else []
    except (ValueError,TypeError):
        return []


def version_list(rows):
    groups=groups_from_metadata(rows)
    complete=complete_groups(rows)
    latest=latest_groups(complete)
    result=[]
    for doc_id,group in groups.items():
        group=complete.get(doc_id,group)
        meta=group[0][1]
        result.append({
            "document_id":doc_id,"catalog_id":catalog_key(meta),"document_family":meta.get("document_family"),"source_file":meta.get("source_file"),"version":meta.get("document_version"),
            "knowledge_base_id":scope_metadata(meta)[0],"folder":scope_metadata(meta)[1],"content_hash":meta.get("content_hash"),"sync_source_id":meta.get("sync_source_id") or None,
            "status":"current" if doc_id in latest else "historical" if doc_id in complete else "incomplete",
            "chunk_count":len(group),"expected_chunks":meta.get("chunk_total"),
            "category":meta.get("category"),"category_source":meta.get("category_source"),
            "document_date":meta.get("document_date"),"summary":meta.get("summary",""),
            "quality_status":meta.get("quality_status"),"quality_score":meta.get("quality_score"),
            "quality_warnings":decode_list(meta,"quality_warnings"),"keywords":decode_list(meta,"keywords"),
            "entities":decode_list(meta,"entities"),"page_count":meta.get("page_count"),
            "media_type":meta.get("media_type"),"language":meta.get("language"),"semantic_method":meta.get("semantic_method"),
            "previous_document_id":meta.get("previous_document_id") or None,
            "indexed_at":meta.get("indexed_at"),
        })
    legacy=defaultdict(list)
    for rid,meta in rows:
        meta=meta or {}
        if meta.get("chunking_schema")!=SCHEMA and meta.get("document_id") not in complete:
            legacy[catalog_key(meta)].append(meta)
    for key,group in legacy.items():
        first=group[0]
        result.append({"document_id":first.get("document_id"),"catalog_id":key,"source_file":first.get("source_file","Unknown"),"knowledge_base_id":scope_metadata(first)[0],"folder":scope_metadata(first)[1],"version":None,"status":"legacy",
                       "chunk_count":len(group),"category":group[0].get("category"),"document_date":first.get("document_date"),"indexed_at":first.get("indexed_at"),"summary":"",
                       "quality_status":None,"quality_warnings":[],"keywords":[],"entities":[]})
    return sorted(result,key=lambda d:(str(d.get("source_file","")).casefold(),-(d.get("version") or 0),d.get("document_id") or ""))
