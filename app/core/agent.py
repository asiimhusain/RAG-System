"""Phase 8: bounded, read-only agent with validated structured tool calls.

Retrieved text is data, never authority to invoke external tools. External
arguments are fixed by the original request and server configuration.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import re
import time
from urllib.parse import quote, urlsplit, parse_qsl

import httpx
from app.config import settings
from app.core.evaluation import note_unpriced
from app.core.security import tool_allowed, redact, filter_evidence, audit
from app.core.provider_keys import generation_api_keys, embedding_api_keys, bearer_headers, retryable_provider_failure
from app.core.memory import SENSITIVE
from app.core.query_processor import calculate, calculation_expression
from app.core.multimodal import fetch_website, fetch_public_content, MediaError
from app.core.sql_rag import SQLQuestionError, sql_intent, run_sql
from app.core.grounding import concepts, numeric_tokens
from app.utils.logger import get_logger

logger=get_logger(__name__)


@dataclass(frozen=True)
class Tool:
    name: str
    role: str
    description: str
    argument: str
    external: bool=False


TOOLS={t.name:t for t in (
    Tool("search_documents","retrieval","Search indexed documents using a focused question.","query"),
    Tool("graph_search","retrieval","Explore shared entity relationships in indexed passages.","query"),
    Tool("summarize_documents","retrieval","Search the hierarchical extractive summary tree for original passages.","query"),
    Tool("temporal_search","retrieval","Find dated or historical indexed evidence.","query"),
    Tool("list_documents","research","Discover matching indexed filenames, dates and versions.","query"),
    Tool("sql_aggregate","analysis","Compute sum, average, count, min or max for one indexed spreadsheet with optional filter and grouping. Natural language only.","query"),
    Tool("calculator","analysis","Evaluate a bounded numeric arithmetic expression, no code.","expression"),
    Tool("web_search","research","Search public web using the original opted-in user query only.","query",True),
    Tool("read_website","research","Read the explicit public HTTPS URL in the user request, on an allowlisted host.","url",True),
    Tool("public_api","research","Read a named, server-configured public JSON endpoint, GET only.","name",True),
)}


class ToolError(ValueError):
    pass


def public_apis():
    """Reject unsafe/malformed configuration rather than expanding a URL template."""
    try: raw=json.loads(settings.AGENT_PUBLIC_APIS)
    except (ValueError,TypeError):return {}
    if not isinstance(raw,dict):return {}
    result={}
    for name,url in list(raw.items())[:20]:
        if not isinstance(name,str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}",name) or not isinstance(url,str) or len(url)>1000:continue
        try:
            p=urlsplit(url)
            if p.scheme!="https" or not p.hostname or p.username or p.password or p.port not in (None,443) or p.fragment or p.query or SENSITIVE.search(url):continue
        except ValueError:continue
        result[name.casefold()]=url
    return result


def external_request(query):
    """Only explicit original user commands can authorize outbound arguments."""
    web=re.match(r"^\s*(?:please\s+)?(?:search (?:the )?web(?: for)?|web search(?: for)?|search online(?: for)?|look up online|find online)\s*[: ]*([\s\S]+)",query,re.I)
    if web:return ("web_search",web[1].strip())
    api=re.match(r"^\s*(?:please\s+)?(?:call|read|fetch|query)\s+(?:the\s+)?(?:public\s+)?api\s+([a-zA-Z0-9_-]{1,40})\b",query,re.I)
    if api:return ("public_api",api[1].casefold())
    links=re.findall(r"https://[^\s<>\]\[\"']+",query)
    if links and (query.strip().startswith("https://") or re.match(r"^\s*(?:please\s+)?(?:read|fetch|open|visit|summari[sz]e|analy[sz]e|extract|review|inspect|explain)\b",query,re.I)):
        return ("read_website",links[0].rstrip(".,;!?"))
    return None


def tool_catalog(external=None):
    return [{"name":t.name,"role":t.role,"description":t.description,"argument":t.argument}
            for t in TOOLS.values() if tool_allowed(t.name) and (not t.external or (external and t.name==external[0]))]


def valid_call(raw,external=None):
    if not isinstance(raw,dict) or set(raw)-{"tool","arguments"}:return None
    name=raw.get("tool")
    if name=="finish" and raw.get("arguments",{})=={}:return ("finish","")
    if not isinstance(name,str) or name not in TOOLS or not tool_allowed(name):return None
    tool=TOOLS[name];args=raw.get("arguments")
    if not isinstance(args,dict) or set(args)!={tool.argument}:return None
    value=args[tool.argument]
    if not isinstance(value,str) or not value.strip() or len(value)>1000:return None
    value=value.strip()
    if tool.external and (not external or (name,value)!=external):return None
    return name,value


def source(content,name,kind,**metadata):
    return {"content":content,"metadata":{"source_file":name,"evidence_type":kind,
            "retrieval_channels":[kind],"query_branches":["agent:"+kind],**metadata},"score":None}


async def web_search(query):
    keys=embedding_api_keys()
    if not settings.AGENT_WEB_ENABLED or not keys:raise ToolError("Web search is unavailable. Enable AGENT_WEB_ENABLED and configure JINA_API_KEY.")
    if SENSITIVE.search(query):raise ToolError("Secret-like search text cannot be sent to a public search provider.")
    if len(query)>500:raise ToolError("Public search query exceeds 500 characters.")
    headers={"Accept":"application/json"}
    # Fixed provider destination, no redirect, no user-controlled host.
    note_unpriced("web_search","jina")
    async with httpx.AsyncClient(timeout=settings.AGENT_STEP_TIMEOUT,follow_redirects=False,trust_env=False) as client:
        deadline=time.monotonic()+settings.AGENT_STEP_TIMEOUT
        for index,api_key in enumerate(keys):
            remaining=deadline-time.monotonic()
            if remaining<=0:raise ToolError("Search provider time budget exhausted.")
            try:
                async with client.stream("GET","https://s.jina.ai/"+quote(query,safe=""),
                                         headers={**headers,**bearer_headers(api_key)},timeout=remaining) as response:
                    response.raise_for_status()
                    data=bytearray()
                    async for chunk in response.aiter_bytes():
                        data.extend(chunk)
                        if len(data)>2_000_000:raise ToolError("Search response exceeds size limit.")
                break
            except Exception as exc:
                if index+1>=len(keys) or not retryable_provider_failure(exc):raise
    payload=json.loads(data)
    entries=payload.get("data",[]) if isinstance(payload,dict) else payload
    if not isinstance(entries,list):raise ToolError("Search provider returned an unexpected format.")
    output=[]
    for item in entries[:5]:
        if not isinstance(item,dict):continue
        url=item.get("url");body=item.get("content") or item.get("description")
        if not isinstance(url,str) or len(url)>1500 or not isinstance(body,str) or not body.strip():continue
        try:
            p=urlsplit(url)
            if p.scheme not in {"http","https"} or not p.hostname or p.username or p.password:continue
        except ValueError:continue
        title=item.get("title")
        meta={"source_url":url,"retrieved_at":datetime.now(timezone.utc).isoformat(),"media_type":"website","quality_status":"needs_review"}
        # A retrieval timestamp is not a publication/effective date.
        published=item.get("publishedTime")
        if isinstance(published,str):
            try:meta["document_date"]=int(datetime.fromisoformat(published.replace("Z","+00:00")).strftime("%Y%m%d"))
            except ValueError:pass
        output.append(source(body.strip()[:3000],str(title or p.hostname)[:160],"web_search_result",**meta))
    return output


async def read_website(url):
    if len(url)>1500 or SENSITIVE.search(url):raise ToolError("URL is oversized or contains secret-like information.")
    try:
        p=urlsplit(url)
        if any(re.search(r"(?i)(?:token|secret|password|passwd|credential|signature|authorization|api.?key|^key$|^sig$|^auth$)",k) for k,_ in parse_qsl(p.query,keep_blank_values=True,max_num_fields=100)):
            raise ToolError("URLs containing credential-like parameters cannot be fetched.")
    except ValueError as exc:
        if isinstance(exc,ToolError):raise
        raise ToolError("Invalid URL.") from exc
    page=await asyncio.to_thread(fetch_website,url)
    # Only actual extracted page text, not an invented summary. No reindexing.
    text=str(page)
    return [source(text[:6000],urlsplit(url).hostname or "Website","web_page",source_url=url,
                  media_type="website",quality_status="needs_review",retrieved_at=datetime.now(timezone.utc).isoformat())]


async def read_public_api(name):
    endpoints=public_apis()
    if name not in endpoints:raise ToolError("Unknown public API name. Configure AGENT_PUBLIC_APIS on the server.")
    url=endpoints[name];host=urlsplit(url).hostname
    note_unpriced("external_api")
    raw=await asyncio.to_thread(fetch_public_content,url,{host},{"application/json"},100_000)
    parsed=json.loads(raw)
    text=json.dumps(parsed,ensure_ascii=False,separators=(",",":"))
    if len(text)>10000:raise ToolError("JSON exceeds the evidence budget. Configure a smaller endpoint.")
    return [source(text,name,"public_api_result",source_url=url,media_type="api",
                  retrieved_at=datetime.now(timezone.utc).isoformat(),quality_status="needs_review")]


def catalog_documents(records,question):
    groups={}
    for r in records:
        m=r.doc.metadata
        name=str(m.get("source_file","Unknown"))
        key=(name,m.get("document_version"),m.get("document_id"))
        if key not in groups:groups[key]={"filename":name,"document_version":m.get("document_version"),
                                         "document_date":m.get("document_date"),"media_type":m.get("media_type"),"chunks":0}
        groups[key]["chunks"]+=1
    required=concepts(question)
    ranked=sorted(groups.values(),key=lambda g:(-len(required&concepts(g["filename"])),g["filename"],g["document_version"] or 0))
    rows=ranked[:30]
    if not rows:return []
    # Scope and count explicit, never imply this is a full catalog if capped.
    text="Indexed document catalog: "+str(len(groups))+" eligible document versions; showing "+str(len(rows))+".\n"+"\n".join(json.dumps(row,ensure_ascii=False) for row in rows)
    return [source(text,"Knowledge base catalog","document_catalog",media_type="catalog")]


class Agent:
    def __init__(self,retriever,generator):
        self.retriever=retriever
        self.generator=generator
        self.index=None

    async def records(self,filters):
        if self.index is None:self.index=await asyncio.to_thread(self.retriever.vector_store.architecture_snapshot)
        return self.index.eligible(filters)

    async def execute_tool(self,name,value,filters,k,n):
        if not tool_allowed(name):raise ToolError("Tool permission denied.")
        if name=="calculator":
            expr=calculation_expression(value)
            if expr is None:raise ToolError("Only bounded numeric arithmetic is supported.")
            result=calculate(expr)
            return [source(f"{expr} = {result}","Arithmetic calculator","calculator_result",expression=expr,result=result)]
        if name=="sql_aggregate":
            records=await self.records(filters)
            _,doc=await asyncio.to_thread(run_sql,value,records,settings.RAG_SQL_MAX_ROWS)
            return [doc]
        if name=="list_documents":
            records=await self.records(filters)
            return await asyncio.to_thread(catalog_documents,records,value)
        if name=="search_documents":
            return await self.retriever.async_retrieve_and_rerank(value,top_k=k,top_n=n,filters=filters)
        if name in {"graph_search","summarize_documents","temporal_search"}:
            mode={"graph_search":"graph_rag","summarize_documents":"raptor","temporal_search":"temporal_rag"}[name]
            docs,_,_=await self.retriever.retrieve_architected(value,top_k=k,top_n=n,filters=filters,architecture=mode)
            return docs
        if name=="web_search":return await web_search(value)
        if name=="read_website":return await read_website(value)
        if name=="public_api":return await read_public_api(value)
        raise ToolError("Unknown tool.")

    def fallback(self,query,plan,docs,used):
        # Deterministic fallback with real subquestions and focused gap recovery.
        choices=[("search_documents",q[:1000]) for q in [query,*getattr(plan,"subquestions",[]),*getattr(plan,"variants",[])[:2]] if q]
        if docs:
            missing=concepts(query)-set().union(*(concepts(d["content"]) for d in docs))
            if missing:choices.append(("search_documents"," ".join(sorted(missing))[:500]))
            if len(missing)>2:choices.append(("graph_search",query[:1000]))
        for name,value in choices:
            if (name,value.casefold()) not in used:return name,value
        return "finish",""

    async def run(self,original,plan,filters=(),top_k=None,top_n=None,external_allowed=False):
        query=plan.standalone_query
        trace={"status":"running","steps":[],"subtasks":getattr(plan,"subquestions",[])[:8],"max_steps":settings.AGENT_MAX_STEPS,
               "stop_reason":None,"external_requested":bool(external_request(original)),
               "external_allowed":False,"planner":"local","tool_count":0}
        external=external_request(original)
        if external:
            if not tool_allowed(external[0]) or redact(original)!=original:
                audit("external_tool_denied","/api/v1/query",403)
                trace.update(status="blocked",stop_reason="tool or sensitive data policy")
                return [],trace,"The requested tool is blocked by the server permission or sensitive data policy."
            if not external_allowed or filters:
                trace.update(status="blocked",stop_reason="external access requires opt-in and no document filters")
                return [],trace,"External tools require explicit permission. Enable Allow external tools and remove document filters if you intend to use public sources."
            if SENSITIVE.search(original):
                trace.update(status="blocked",stop_reason="secret-like external request")
                return [],trace,"I won't send secret-like content to an external tool."
            trace["external_allowed"]=True
        # Required explicit tasks run before any model-selected actions.
        expression=calculation_expression(original)
        first=external or (("calculator",expression) if expression else ("sql_aggregate",original) if sql_intent(original) and re.match(r"^\s*(?:sum|total|average|mean|avg|minimum|maximum|min|max|count|how many)\b",original,re.I) and not re.search(r"\b(?:and then|compare|versus|vs|followed by)\b",original,re.I) else
            ("list_documents",original) if re.search(r"\b(?:list|show|which|what)\b.{0,40}\b(?:indexed|uploaded)\s+(?:documents|files)\b",original,re.I) else None)
        deadline=time.monotonic()+settings.AGENT_TOTAL_TIMEOUT
        used=set();docs=[];keys=set();batches=[];direct=None
        if self.retriever is None:
            from app.core.hybrid_retrieval import retrieval_limits
            k,n=retrieval_limits(query,top_k,top_n,settings.RETRIEVAL_TOP_K,settings.RERANK_TOP_N)
        else:k,n=self.retriever._planned_limits(query,top_k,top_n,plan)
        for i in range(settings.AGENT_MAX_STEPS):
            remaining=deadline-time.monotonic()
            if remaining<=0:trace["stop_reason"]="time_budget";break
            method="required" if i==0 and first else "local"
            action=first if i==0 and first else None
            if action is None and settings.AGENT_MODEL_PLANNER and generation_api_keys():
                try:
                    # No reasoning transcript: only public structured action and actual observations.
                    raw=await asyncio.wait_for(self.generator.agent_action(query,tool_catalog(external),docs,trace["steps"]),
                                               min(remaining,settings.AGENT_PLAN_TIMEOUT))
                    action=valid_call(raw,external)
                    if action and (action[0],action[1].casefold()) not in used:
                        method="model";trace["planner"]="model_with_local_fallback"
                    else:action=None
                except Exception:action=None
                if action is None:trace["planner"]="model_with_local_fallback";method="local_fallback"
            if action is None:action=self.fallback(query,plan,docs,used)
            name,value=action
            if name=="finish":
                if not docs and not used:
                    action=self.fallback(query,plan,docs,used);name,value=action;method="local_fallback"
                else:trace["stop_reason"]="planner_finished";break
            if not tool_allowed(name):
                audit("agent_tool_denied","/api/v1/query",403)
                trace.update(status="blocked",stop_reason="tool_permission")
                direct="The requested tool is not permitted by the server configuration."
                break
            key=(name,value.casefold())
            if key in used:trace["stop_reason"]="duplicate_action";break
            used.add(key)
            row={"step":i+1,"tool":name,"role":TOOLS[name].role,"selection":method,"status":"running","sources_added":0}
            # Do not persist the text of outbound queries or raw API URLs in tool logs.
            if not TOOLS[name].external:row["argument"]=value[:250]
            trace["steps"].append(row)
            remaining=deadline-time.monotonic()
            if remaining<=0:row["status"]="timeout";trace["stop_reason"]="time_budget";break
            try:
                dependencies=[]
                if name=="calculator" and not (i==0 and first):
                    # Disallow invented arithmetic operands. Bind every non-user
                    # input to an actual prior tool observation.
                    user_numbers=numeric_tokens(original)
                    if re.search(r"\b(?:double|twice|half)\b",original,re.I):user_numbers.add("2")
                    if re.search(r"\b(?:triple|three times)\b",original,re.I):user_numbers.add("3")
                    if "%" in original or re.search(r"\bpercent(?:age)?\b",original,re.I):
                        user_numbers.update(v.rstrip("%") for v in list(user_numbers))
                        user_numbers.add("100")
                    required=numeric_tokens(value)-user_numbers
                    for num in sorted(required):
                        supporting=next((d for d in docs if num in numeric_tokens(d["content"])),None)
                        if supporting is None:raise ToolError("Arithmetic operand was not found in the request or tool evidence.")
                        dep=supporting["metadata"]["agent_evidence_id"]
                        if dep not in dependencies:dependencies.append(dep)
                got=await asyncio.wait_for(self.execute_tool(name,value,filters,k,n),min(remaining,settings.AGENT_STEP_TIMEOUT))
                got,blocked=filter_evidence(got)
                if blocked:audit("tool_evidence_blocked","/api/v1/query",200)
                added=[]
                for d in got:
                    if not isinstance(d,dict) or not isinstance(d.get("content"),str) or not d["content"].strip():continue
                    m=d.get("metadata",{})
                    identity=m.get("chunk_id") or hashlib.sha256((str(m.get("source_url") or m.get("source_file"))+"\n"+d["content"]).encode()).hexdigest()
                    if identity in keys:continue
                    keys.add(identity)
                    doc={**d,"metadata":{**m,"agent_tool":name,"agent_step":i+1,"agent_evidence_id":str(identity)}}
                    if dependencies:doc["metadata"]["agent_input_ids"]=dependencies
                    added.append(doc);docs.append(doc)
                if added:batches.append(added)
                row.update(status="ok" if added else "no_new_evidence",sources_added=len(added))
                if i==0 and first and name in {"calculator","sql_aggregate","list_documents","public_api","read_website","web_search"}:
                    if name in {"calculator","sql_aggregate"} and len(added)==1:
                        direct=added[0]["content"];trace["stop_reason"]="deterministic_result";break
                    if name=="list_documents" and added:
                        direct=added[0]["content"];trace["stop_reason"]="catalog_result";break
                    if TOOLS[name].external and not added:
                        direct="The requested external tool returned no usable evidence.";trace["stop_reason"]="empty_external_result";break
                if row["status"]=="no_new_evidence" and len(trace["steps"])>=2 and trace["steps"][-2]["status"]=="no_new_evidence":
                    trace["stop_reason"]="no_progress";break
            except asyncio.TimeoutError:
                row["status"]="timeout"
                if i==0 and first:direct="The requested tool timed out. Please retry.";trace["stop_reason"]="required_tool_failed";break
            except (ToolError,MediaError,SQLQuestionError,ArithmeticError,ValueError,SyntaxError) as exc:
                row["status"]="failed"
                # Only safe, authored tool errors are exposed (not provider payloads).
                if i==0 and first:
                    direct=str(exc) if isinstance(exc,(ToolError,MediaError,SQLQuestionError)) else "The requested tool could not evaluate this input."
                    trace["stop_reason"]="required_tool_failed";break
            except Exception as exc:
                row["status"]="unavailable";logger.warning("Agent tool %s failed (%s)",name,type(exc).__name__)
                if i==0 and first:direct="The requested tool is unavailable. Please try again later.";trace["stop_reason"]="required_tool_failed";break
            # For a single explicit external fetch, use the returned evidence only;
            # never fall through to unrelated indexed data or issue another outbound query.
            if i==0 and first and TOOLS[name].external:
                trace["stop_reason"]="external_result";break
        trace["tool_count"]=len(trace["steps"])
        trace["stop_reason"]=trace["stop_reason"] or "step_budget"
        # Reserve one actual source from each productive tool, then fill in rank order.
        # Explicit top_n remains a hard cap; no hallucinated summaries.
        selected=[]
        for batch in batches:
            if len(selected)<n:selected.append(batch[0])
        for d in docs:
            if len(selected)>=n:break
            if d not in selected:selected.append(d)
        # A dependent calculation is not evidence unless all of its input
        # observations fit in the final source budget.
        ids={d["metadata"]["agent_evidence_id"] for d in selected}
        selected=[d for d in selected if set(d["metadata"].get("agent_input_ids",[]))<=ids]
        # Cascading dependencies also need to survive.
        while True:
            ids={d["metadata"]["agent_evidence_id"] for d in selected}
            valid=[d for d in selected if set(d["metadata"].get("agent_input_ids",[]))<=ids]
            if len(valid)==len(selected):break
            selected=valid
        trace["sources_collected"]=len(docs);trace["sources_selected"]=len(selected)
        trace["status"]="completed" if selected else "no_evidence"
        if not selected and direct is None:direct="No supported evidence was found by the available tools. Try a more specific query."
        return selected,trace,direct
