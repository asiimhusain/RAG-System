"""Advanced RAG strategies over an immutable, filter-scoped Pinecone snapshot.

Graph edges and tree summaries guide retrieval; only original chunks or explicitly
computed SQL results are returned as evidence. No external tools execute here.
"""
from __future__ import annotations
import asyncio
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from datetime import date
import json
import math
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import numpy as np
from app.config import settings
from app.core.hybrid_retrieval import Candidate, terms, expand_query, unit
from app.core.query_processor import extract_entities
from app.core.sql_rag import run_sql, sql_intent, SQLQuestionError
from app.utils.logger import get_logger

logger=get_logger(__name__)
NOISE=set("explain describe tell show give provide detail details according document documents knowledge base file files report information answer please based uploaded related latest current compare comparison difference differences relationship relate connection connected link between overview summary summarize summarise analysis analyze analyse list identify find determine many much briefly detailed what who when where which how why as of before after during year years changed changes past earlier historical then now".split())


def meaningful(query):
    return {t for t in terms(query) if len(t)>1 and t not in NOISE}


def evidence_report(query,candidates):
    required=meaningful(query)
    matched=set()
    for c in candidates[:8]:matched.update(required.intersection(terms(c.record.doc.page_content)))
    coverage=len(matched)/len(required) if required else (1.0 if candidates else 0.0)
    return {"status":"empty" if not candidates else "partial" if coverage<settings.RAG_EVIDENCE_COVERAGE else "lexically_supported",
            "lexical_coverage":round(coverage,3),"missing_terms":sorted(required-matched)[:10],"candidate_count":len(candidates),
            "assessment_kind":"candidate lexical coverage heuristic, not factual confidence"}


def choose_architecture(requested,plan,query,filters):
    if requested not in {"auto","adaptive_rag"}:return requested,"explicit selection"
    q=query.casefold()
    if re.search(r"\b(?:as of|as at|before|during|after|between)\s+\d{4}|\b(?:timeline|historical|latest version|latest policy|over time|in \d{4})\b",q):
        return "temporal_rag","time-sensitive question"
    if sql_intent(q) or (any((key=="media_type" and val=="spreadsheet") or (key=="source_file" and str(val).lower().endswith((".csv",".xlsx"))) for key,_,val in filters) and re.search(r"\b(sum|total|average|count|minimum|maximum|how many)\b",q)):
        return "sql_rag","structured aggregate"
    if re.search(r"\b(?:relationship|related to|connected to|connection|dependencies|dependency|graph|linked to)\b",q):
        return "graph_rag","relationship exploration"
    if re.search(r"\b(?:multi-hop|indirectly|through which|which .+ and (?:who|what|where))\b",q):
        return "multi_hop","dependent evidence"
    if getattr(plan,"intent","")=="summary" or re.search(r"\b(?:summari[sz]e|overview|overall themes|high-level summary)\b",q):
        return "raptor","hierarchical overview"
    if getattr(plan,"subquestions",[]) or getattr(plan,"intent","")=="comparison":
        return "fusion_rag","multi-question coverage"
    if getattr(plan,"complexity","simple")=="complex":return "agentic_rag","complex query"
    if getattr(plan,"complexity","simple")=="moderate":return "self_rag","additional evidence assessment"
    return "hybrid","simple knowledge lookup"


def source_entities(text,metadata=None):
    values=extract_entities(text[:5000])
    # Also recognize single title-case names and project/identifier tokens. Do
    # not treat the whole document's profile entities as passage-level facts.
    values.extend(re.findall(r"\b[A-Z][a-z]{2,}\b|\b[A-Z][A-Z0-9_-]{1,30}\b|\b[A-Za-z]+[_-][A-Za-z0-9_-]{2,30}\b",text[:5000]))
    return {v.casefold() for v in values if meaningful(v) and len(v)<=80 and v.casefold() not in NOISE} 


def graph_candidates(query,records,base,k):
    """Bipartite passage/entity graph with co-occurrence edges, not asserted relations."""
    by_entity=defaultdict(list); entities={}; by_id={r.id:r for r in records}
    for r in records:
        es=set(sorted(source_entities(r.doc.page_content))[:30]);entities[r.id]=es
        for e in es:by_entity[e].append(r.id)
    starters=source_entities(query)
    qterms=meaningful(query)
    starters.update(e for e in by_entity if set(terms(e)) and set(terms(e))<=qterms)
    starters={e for e in starters if e in by_entity}
    if not starters:
        for c in base[:2]:starters.update(entities.get(c.record.id,set()))
    # Common entity labels are noisy; bound fanout and prefer rare bridge nodes.
    scores={}; paths={}; seen_entity=set(); seen_record=set()
    frontier=deque((e,0,(e,)) for e in sorted(starters,key=lambda e:(len(by_entity.get(e,[])),e))[:12])
    while frontier and len(seen_record)<max(40,k*5):
        entity,depth,path=frontier.popleft()
        if entity in seen_entity or depth>1:continue
        seen_entity.add(entity)
        linked=sorted(by_entity[entity],key=lambda rid:(-len(qterms.intersection(by_id[rid].tokens)),rid))[:20]
        for rid in linked:
            record=by_id[rid]
            score=(1/(depth+1))*(.5+.5*len(qterms.intersection(record.tokens))/max(1,len(qterms)))
            if score>scores.get(rid,-1):scores[rid]=score;paths[rid]=path
            if rid in seen_record:continue
            seen_record.add(rid)
            if depth<1:
                bridges=sorted(entities[rid]-seen_entity,key=lambda e:(len(by_entity[e]),e))
                for bridge in [e for e in bridges if len(by_entity[e])>1][:5]:
                    frontier.append((bridge,depth+1,(*path,bridge)))
    ranked=sorted(scores,key=lambda rid:(-scores[rid],rid))[:k]
    candidates=[Candidate(by_id[rid],scores[rid],("entity_graph",),by_id[rid].doc.page_content,(rid,),("graph_rag",)) for rid in ranked]
    return candidates,{"entity_nodes":len(by_entity),"visited_passages":len(seen_record),"seed_entities":sorted(starters)[:10],
                       "paths":[{"chunk_id":rid,"shared_entities":list(paths[rid])} for rid in ranked[:5]],"edge_type":"shared mention, not proven relationship"}


@dataclass
class SummaryNode:
    id:str
    summary:str
    vector:np.ndarray
    leaves:tuple
    depth:int


def summary_text(nodes):
    # Extractive summaries only. Each node preserves a set of leaf identifiers.
    selected=[]
    for node in nodes:
        part=node.summary.strip().splitlines()[0][:160]
        if part and part not in selected:selected.append(part)
    return " | ".join(selected)[:1100]


def raptor_tree(records):
    import numpy as np

    """Recursively cluster by centroid similarity (bounded fanout), then summarize."""
    if not records:return []
    nodes=[SummaryNode(r.id,r.doc.page_content[:350],r.vector,(r,),0) for r in records]
    all_nodes=[]
    level=nodes
    depth=0
    while len(level)>1 and depth<10:
        depth+=1
        remaining=list(level); next_level=[]
        while remaining:
            seed=remaining.pop(0)
            nearest=sorted(range(len(remaining)),key=lambda i:(-float(np.dot(seed.vector,remaining[i].vector)),remaining[i].id))[:5]
            group=[seed,*[remaining[i] for i in nearest]]
            for i in sorted(nearest,reverse=True):remaining.pop(i)
            leaves=tuple(r for n in group for r in n.leaves)
            centroid=unit(np.mean([r.vector for r in leaves],axis=0))
            node=SummaryNode(f"level-{depth}-{len(next_level)}",summary_text(group),centroid,leaves,depth)
            next_level.append(node)
        all_nodes.extend(next_level);level=next_level
    # Single leaf remains a valid source; other cases always have parents.
    return all_nodes or nodes


def raptor_candidates(query,records,vector,k):
    import numpy as np

    nodes=raptor_tree(records);q=meaningful(query);v=unit(vector)
    ranked=sorted(nodes,key=lambda n:(-(.65*float(np.dot(v,n.vector))+.35*len(q.intersection(terms(n.summary)))/max(1,len(q))),-n.depth,n.id))
    chosen=[];seen=set()
    for node in ranked[:max(k,4)]:
        best=sorted(node.leaves,key=lambda r:(-(.65*float(np.dot(v,r.vector))+.35*len(q.intersection(r.tokens))/max(1,len(q))),r.id))
        for r in best[:2]:
            if r.id not in seen:
                seen.add(r.id);chosen.append(Candidate(r,1/(1+len(chosen)*.1),("recursive_summary_tree",),r.doc.page_content,(r.id,),("raptor",)))
                if len(chosen)>=k:break
        if len(chosen)>=k:break
    return chosen,{"summary_nodes":len(nodes),"tree_depth":max((n.depth for n in nodes),default=0),"leaf_count":len(records),
                   "selected_nodes":[{"node":n.id,"depth":n.depth,"leaf_count":len(n.leaves)} for n in ranked[:5]],
                   "summary_type":"extractive semantic clustering"}


def date_number(value, end=False):
    try:
        if not 1000<=int(value[:4])<=9999:raise ValueError()
        if len(value)==4:
            date(int(value),1,1)
            return int(value+("1231" if end else "0101"))
        return int(date.fromisoformat(value).strftime("%Y%m%d"))
    except (ValueError,TypeError):raise ValueError("Invalid date in temporal query.")


def temporal_window(query):
    q=query.casefold();stamp=r"(\d{4}(?:-\d{2}-\d{2})?)"
    m=re.search(r"\b(?:as of|as at|before)\s+"+stamp,q)
    if m:
        value=date_number(m[1],end=not q[m.start():].startswith("before"))
        if q[m.start():].startswith("before"):
            from datetime import timedelta
            d=date.fromisoformat(str(value)[:4]+"-"+str(value)[4:6]+"-"+str(value)[6:])
            value=int((d-timedelta(days=1)).strftime("%Y%m%d"))
        return "as_of",None,value
    m=re.search(r"\bbetween\s+"+stamp+r"\s+(?:and|to)\s+"+stamp,q)
    if m:
        lo,hi=date_number(m[1]),date_number(m[2],end=True)
        if lo>hi:raise ValueError("The date range is reversed.")
        return "range",lo,hi
    m=re.search(r"\b(?:in|during|after)\s+"+stamp,q)
    if m:
        lo=date_number(m[1]);hi=date_number(m[1],end=True)
        if q[m.start():].startswith("after"):
            from datetime import timedelta
            d=date.fromisoformat(str(hi)[:4]+"-"+str(hi)[4:6]+"-"+str(hi)[6:])
            if d==date.max:raise ValueError("Date is outside the supported range.")
            return "range",int((d+timedelta(days=1)).strftime("%Y%m%d")),None
        return "range",lo,hi
    return ("latest" if "latest" in q or "current" in q else "timeline"),None,None


def match_filters(record,filters):
    from app.core.document_catalog import metadata_matches
    return metadata_matches(record.doc.metadata,filters)


def temporal_candidates(index,query,filters,k,vector):
    import numpy as np

    mode,lo,hi=temporal_window(query)
    explicit=any(key in {"document_id","document_version"} for key,_,_ in filters)
    historical=mode in {"as_of","range","timeline"} or explicit
    valid=index.historical_ids if historical else index.current_ids
    records=[]
    for r in index.records.values():
        m=r.doc.metadata;d=m.get("document_date")
        if r.id not in valid or not isinstance(d,int) or not match_filters(r,filters):continue
        if (lo is not None and d<lo) or (hi is not None and d>hi):continue
        records.append(r)
    if mode=="as_of" and not explicit:
        latest={}
        for r in records:
            m=r.doc.metadata;family=m.get("document_family") or m.get("source_file",r.id)
            key=(m["document_date"],m.get("document_version") or 0,m.get("document_id") or r.id)
            latest[family]=max(key,latest.get(family,key))
        records=[r for r in records if (r.doc.metadata["document_date"],r.doc.metadata.get("document_version") or 0,
                    r.doc.metadata.get("document_id") or r.id)==latest[r.doc.metadata.get("document_family") or r.doc.metadata.get("source_file",r.id)]]
    q=meaningful(query);v=unit(vector)
    def relevance(r):return .6*float(np.dot(v,r.vector))+.4*len(q.intersection(r.tokens))/max(1,len(q))
    records.sort(key=lambda r:(-relevance(r),-r.doc.metadata["document_date"],r.id))
    if mode=="latest" and records:
        # Only use latest dated matching evidence among similarly relevant records.
        top=records[:max(k,3)];latest=max(r.doc.metadata["document_date"] for r in top if relevance(r)>=relevance(top[0])-.15)
        records=[r for r in top if r.doc.metadata["document_date"]==latest]
    if mode in {"range","timeline"}:
        # Reserve evidence across different dates, then fill by relevance.
        unique={};rest=[]
        for r in records:
            d=r.doc.metadata["document_date"]
            if d not in unique:unique[d]=r
            else:rest.append(r)
        records=[*unique.values(),*rest]
    result=[Candidate(r,max(.05,1/(1+i*.1)),("temporal_index",),r.doc.page_content,(r.id,),("temporal_rag",)) for i,r in enumerate(records[:k])]
    return result,{"mode":mode,"from":lo,"to":hi,"dated_candidates":len(records),"dates":sorted({r.doc.metadata["document_date"] for r in records[:k]}),
                   "date_source":"document_date metadata; undated documents excluded"}


def bridge_queries(query,candidates,seen):
    query_terms=meaningful(query)
    entities=Counter()
    for c in candidates[:5]:
        entities.update(source_entities(c.record.doc.page_content))
    ranked=sorted(entities,key=lambda e:(-entities[e],-len(e),e))
    missing=evidence_report(query,candidates)["missing_terms"]
    extra=" ".join(missing or sorted(query_terms)[:6])
    output=[]
    for e in ranked:
        if set(terms(e))<=query_terms:continue
        # Bridge terms must come from retrieved text and be searched verbatim.
        follow=f"{e} {extra}".strip()[:500]
        if follow.casefold() not in seen:
            output.append((e,follow))
            if len(output)>=2:break
    return output


class ArchitectureEngine:
    def __init__(self,retriever):
        self.retriever=retriever
        self.store=retriever.vector_store

    async def execute(self,query,plan,k,n,filters,requested):
        search=plan.standalone_query if plan else query
        mode,reason=choose_architecture(requested,plan,search,filters)
        trace={"requested":requested,"selected":mode,"reason":reason,"steps":[],"reflection_requested":mode=="self_rag"}
        if mode=="sql_rag":
            try:
                index=await asyncio.to_thread(self.store.architecture_snapshot)
                answer,source=await asyncio.to_thread(run_sql,search,index.eligible(filters),settings.RAG_SQL_MAX_ROWS)
                trace["steps"].append({"action":"read_only_sql","status":"computed","rows":source["metadata"]["matched_rows"]})
                return [source],trace,answer
            except SQLQuestionError as exc:
                trace["steps"].append({"action":"read_only_sql","status":"not_computed"})
                return [],trace,str(exc)
        index=None
        if mode=="temporal_rag":
            index=await asyncio.to_thread(self.store.architecture_snapshot)
            try:
                vector=await self.store.embeddings.aembed_query(search)
                candidates,info=await asyncio.to_thread(temporal_candidates,index,search,filters,k,vector)
            except ValueError as exc:
                trace["steps"].append({"action":"temporal_index","status":"invalid_date"})
                return [],trace,str(exc)
            trace["steps"].append({"action":"temporal_index",**info})
            trace["evidence"]=evidence_report(search,candidates)
            if not candidates:return [],trace,"No dated evidence matches this time range in the selected knowledge base."
            # No generic fallback to current/undated records for a historical request.
            if info["mode"] in {"range","timeline"}:
                chosen=candidates[:n]
                chosen.sort(key=lambda c:(c.record.doc.metadata["document_date"],c.record.id))
                docs=self.retriever._finish(search,chosen,n,False)
                docs.sort(key=lambda d:(d["metadata"]["document_date"],d["metadata"].get("chunk_id","")))
                return docs,trace,None
            return await self.retriever._rerank_candidates(search,candidates,n),trace,None
        base=await self.retriever._planned_candidates(plan,k,filters) if plan else await self.store.ahybrid_search(search,k,filters)
        trace["steps"].append({"action":"hybrid_retrieval","candidates":len(base)})
        branches=[("initial",base,1.5)]
        candidates=base
        # Scope all local graph/tree traversals and every follow-up search identically.
        async def snapshot_records():
            nonlocal index
            if index is None:index=await asyncio.to_thread(self.store.architecture_snapshot)
            records=index.eligible(filters)
            limit=settings.RAG_ARCHITECTURE_MAX_RECORDS
            if len(records)>limit:
                seeds={c.record.id for c in base}
                lexical={rid:i for i,rid in enumerate(index.bm25(search,records,limit))}
                records=sorted(records,key=lambda r:(r.id not in seeds,lexical.get(r.id,limit),r.id))[:limit]
                trace["steps"].append({"action":"scope_limit","records":limit})
            return records
        async def optional_search(label,question,weight=.8):
            try:
                hits=await asyncio.wait_for(self.store.ahybrid_search(question,k,filters),settings.QUERY_BRANCH_TIMEOUT_SECONDS)
                branches.append((label,hits,weight))
                trace["steps"].append({"action":label,"query":question,"candidates":len(hits)})
            except Exception as exc:
                trace["steps"].append({"action":label,"status":"unavailable"})
                logger.warning("Optional architecture branch failed (%s)",type(exc).__name__)
        async def graph():
            try:
                records=await snapshot_records()
                hits,info=await asyncio.to_thread(graph_candidates,search,records,candidates,k)
                branches.append(("graph_rag",hits,1.2));trace["steps"].append({"action":"entity_graph",**info})
            except Exception as exc:
                trace["steps"].append({"action":"entity_graph","status":"unavailable"})
                logger.warning("Graph branch failed (%s)",type(exc).__name__)
        async def raptor():
            try:
                records=await snapshot_records()
                vector=await self.store.embeddings.aembed_query(search)
                hits,info=await asyncio.to_thread(raptor_candidates,search,records,vector,k)
                branches.append(("raptor",hits,1.2));trace["steps"].append({"action":"recursive_summary_tree",**info})
            except Exception as exc:
                trace["steps"].append({"action":"recursive_summary_tree","status":"unavailable"})
                logger.warning("Summary branch failed (%s)",type(exc).__name__)
        def fuse():
            return self.retriever._fuse_queries(branches,k)
        if mode=="graph_rag":await graph();candidates=fuse()
        elif mode=="raptor":await raptor();candidates=fuse()
        elif mode=="fusion_rag":
            variants=[q for q in (getattr(plan,"subquestions",[]) or [])+list(getattr(plan,"variants",[]) or []) if q.casefold()!=search.casefold()]
            if not variants:
                expanded=expand_query(search)
                variants=[expanded] if expanded.casefold()!=search.casefold() else []
            for i,q in enumerate(list(dict.fromkeys(variants))[:2]):await optional_search(f"fusion:{i+1}",q)
            candidates=fuse()
        elif mode in {"corrective_rag","self_rag","agentic_rag","multi_hop"}:
            seen={search.casefold()}
            for round_index in range(settings.RAG_MAX_RETRIEVAL_ROUNDS):
                assessment=evidence_report(search,candidates)
                trace["steps"].append({"action":"evidence_check","round":round_index+1,**assessment})
                if assessment["status"]=="lexically_supported" and mode not in {"multi_hop","agentic_rag"}:break
                if assessment["status"]=="lexically_supported" and mode=="agentic_rag" and round_index>0:break
                before={c.record.id for c in candidates}
                if mode in {"multi_hop","agentic_rag"}:
                    bridges=bridge_queries(search,candidates,seen)
                    if bridges:
                        for entity,q in bridges:
                            seen.add(q.casefold());await optional_search(f"hop:{round_index+1}:{entity}",q,1.0)
                    elif round_index==0:await graph()
                    elif mode=="agentic_rag":await raptor()
                else:
                    reformulated=" ".join(assessment["missing_terms"] or sorted(meaningful(search)))
                    if reformulated and reformulated.casefold() not in seen:
                        seen.add(reformulated.casefold());await optional_search(f"corrective:{round_index+1}",reformulated)
                    elif round_index==0:await graph()
                candidates=fuse()
                if {c.record.id for c in candidates}==before:
                    trace["steps"].append({"action":"stop","reason":"no new evidence"});break
        trace["evidence"]=evidence_report(search,candidates)
        if not candidates:return [],trace,"No matching evidence was found in the selected knowledge base."
        docs=await self.retriever._rerank_candidates(search,candidates,n)
        return docs,trace,None
