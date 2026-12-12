"""Local, privacy-minimizing quality metrics and request monitoring."""
from __future__ import annotations
import asyncio
import json
import math
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from statistics import mean
from app.config import settings
from app.core.grounding import concepts, CITATION, normalized
from app.utils.logger import get_logger
from app.core.security import provider_observed

logger=get_logger(__name__)
_current=ContextVar("rag_evaluation_trace",default=None)
QUALITY_KEYS=("faithfulness","answer_relevancy","citation_accuracy","citation_reference_accuracy")
BENCHMARK_KEYS=("faithfulness","answer_relevancy","context_precision","context_recall","recall_at_k","reciprocal_rank_at_k","citation_accuracy","reference_answer_f1")

def ratio(a,b):
    return round(a/b,6) if b else None

def quality(query,answer,docs,analysis):
    """Model-assisted support only for reviewed text that actually reached the user."""
    q=concepts(query);a=concepts(answer)
    relevancy=ratio(len(q&a),len(q))
    known={d.get("metadata",{}).get("citation_id") for d in docs}
    matches=re.findall(r"\[([sS]\d+)\]",answer)
    ref_accuracy=ratio(sum(s in known and re.fullmatch(r"S[1-9]\d{0,5}",s) is not None for s in matches),len(matches))
    report=analysis.get("grounding") or {}
    claims=report.get("claims",[]) if report.get("status") in {"verified","partial_verified"} else []
    # Discard stale drafts retained by a failed review or subsequently revised text.
    claims=[c for c in claims if isinstance(c.get("text"),str) and normalized(c["text"]) in normalized(answer)]
    supported=sum(c.get("status")=="supported" for c in claims)
    citation_total=citation_supported=0
    for claim in claims:
        cited=[f"S{n}" for n in CITATION.findall(claim["text"])]
        evidence={e.get("source") for e in claim.get("evidence",[])}
        citation_total+=len(cited)
        if claim.get("status")=="supported" and claim.get("citation_valid"):
            citation_supported+=sum(s in known and s in evidence for s in cited)
    return {"faithfulness":ratio(supported,len(claims)),
            "answer_relevancy":relevancy,
            "citation_accuracy":ratio(citation_supported,citation_total),
            "citation_reference_accuracy":ref_accuracy,
            "reviewed_claims":len(claims),"supported_claims":supported,
            "assessed_citations":citation_total,"citation_mentions":len(matches)}

def benchmark(query,answer,docs,analysis,expected,id_kind,k,reference_answer=None,ratings=None):
    """Gold identifiers are explicit relevance labels, not inferred from retrieval scores."""
    gold=set(expected);field="chunk_id" if id_kind=="chunk" else "document_id"
    seen=set();hits=[];first=None;precision_sum=0
    for rank,doc in enumerate(docs,1):
        key=doc.get("metadata",{}).get(field)
        if key in gold and key not in seen:
            seen.add(key);hits.append(rank);precision_sum+=len(hits)/rank
            if first is None:first=rank
    metrics=quality(query,answer,docs,analysis)
    methods={"faithfulness":"reviewed displayed claims (model-assisted)","answer_relevancy":"question concept coverage proxy",
             "citation_accuracy":"reviewed claim-citation support (model-assisted)","citation_reference_accuracy":"citation identifier validity"}
    metrics.update(context_precision=round(precision_sum/len(hits),6) if hits else 0.0,
                   context_recall=ratio(len(seen),len(gold)),
                   recall_at_k=ratio(sum(rank<=k for rank in hits),len(gold)),
                   reciprocal_rank_at_k=round(1/first,6) if first and first<=k else 0.0,
                   returned_contexts=len(docs),gold_count=len(gold),relevant_hits=len(hits))
    for key in ("context_precision","context_recall","recall_at_k","reciprocal_rank_at_k"):methods[key]="owner-labeled exact "+id_kind+" IDs; final context order"
    r=concepts(reference_answer or "");a=concepts(answer)
    metrics["reference_answer_f1"]=round(2*len(a&r)/(len(a)+len(r)),6) if r else None
    methods["reference_answer_f1"]="reference concept-overlap F1 heuristic"
    for key,value in (ratings or {}).items():
        if value is not None:
            metrics[key]=value;methods[key]="owner rating"
    return {"metrics":metrics,"methods":methods,"k":k,"id_kind":id_kind}

def finite(value):
    return isinstance(value,(int,float)) and not isinstance(value,bool) and math.isfinite(value) and 0<=value<1e12

def usage_cost(service,model,usage):
    usage=usage if isinstance(usage,dict) else {}
    input_tokens=usage.get("prompt_tokens",usage.get("input_tokens"))
    output_tokens=usage.get("completion_tokens",usage.get("output_tokens"))
    total_tokens=usage.get("total_tokens")
    input_tokens=int(input_tokens) if finite(input_tokens) else None
    output_tokens=int(output_tokens) if finite(output_tokens) else None
    total_tokens=int(total_tokens) if finite(total_tokens) else None
    cost=None;basis="unknown"
    if service=="llm" and settings.EVAL_TRUST_PROVIDER_COST_USD and finite(usage.get("cost")):
        cost=float(usage["cost"]);basis="provider_reported"
    else:
        try:
            if service=="llm":
                prices=json.loads(settings.PERF_MODEL_PRICES)[model]
                p,o=prices["input"],prices["output"]
                if finite(p) and finite(o) and input_tokens is not None and output_tokens is not None:
                    cost=(input_tokens*p+output_tokens*o)/1e6;basis="configured_prices"
            else:
                price=json.loads(settings.EVAL_SERVICE_PRICES).get(service+":"+model)
                if finite(price) and total_tokens is not None:
                    cost=total_tokens*price/1e6;basis="configured_prices"
        except (ValueError,KeyError,TypeError,AttributeError):pass
    return {"input_tokens":input_tokens,"output_tokens":output_tokens,"total_tokens":total_tokens,"cost_usd":cost,"cost_basis":basis}

class QueryTrace:
    def __init__(self,stream):
        self.start=time.perf_counter();self.stream=stream;self.first=None
        self.calls=[];self.lock=threading.Lock();self.quality={};self.route=None;self.architecture=None;self.grounding_status=None
        self.status="incomplete"
    def begin(self,service,model):
        row={"service":service,"model":model,"status":"unknown","cost_usd":None}
        with self.lock:self.calls.append(row)
        return row
    def payload(self,success):
        with self.lock:calls=[dict(r) for r in self.calls]
        known=[c["cost_usd"] for c in calls if c.get("cost_usd") is not None]
        cost=sum(known)
        complete=len(known)==len(calls)
        timings={}
        for call in calls:
            elapsed=call.get("latency_ms")
            if elapsed is None:continue
            row=timings.setdefault(call["service"],{"calls":0,"total_ms":0.0})
            row["calls"]+=1;row["total_ms"]+=elapsed
        for row in timings.values():
            row["mean_ms"]=round(row["total_ms"]/row["calls"],3)
            row["total_ms"]=round(row["total_ms"],3)
        return {"stream":self.stream,"status":self.status,"latency_ms":round(1000*(time.perf_counter()-self.start),3),
                "ttft_ms":round(1000*(self.first-self.start),3) if self.first is not None else None,
                "route":self.route,"architecture":self.architecture,"grounding_status":self.grounding_status,"quality":self.quality,
                "provider_calls":len(calls),"provider_timings_ms":timings,"priced_calls":len(known),"known_cost_usd":round(cost,10),
                "cost_per_query_usd":round(cost,10) if complete and success else None,
                "price_complete":complete,"input_tokens":sum(c.get("input_tokens") or 0 for c in calls),
                "output_tokens":sum(c.get("output_tokens") or 0 for c in calls),
                "total_reported_tokens":sum(c.get("total_tokens") if c.get("total_tokens") is not None else (c.get("input_tokens") or 0)+(c.get("output_tokens") or 0) for c in calls),
                "cost_basis_counts":{key:sum(c.get("cost_basis")==key for c in calls) for key in ("provider_reported","configured_prices")},
                "usage_calls":sum(c.get("total_tokens") is not None or c.get("input_tokens") is not None for c in calls),
                "service_counts":{key:sum(c["service"]==key for c in calls) for key in sorted({c["service"] for c in calls})}}

@contextmanager
def provider_call(service,model):
    """Account for each attempted provider request, including unsuccessful retries."""
    trace=_current.get()
    row=trace.begin(service,model) if trace else None
    started=time.monotonic();success=False
    def finish(payload=None):
        nonlocal success
        success=True
        if row is None:return
        try:
            usage=payload.get("usage") if isinstance(payload,dict) else None
            actual=payload.get("model") if isinstance(payload,dict) else None
            with trace.lock:row.update(usage_cost(service,actual if isinstance(actual,str) else model,usage),status="success")
        except Exception:pass
    try:yield finish
    except BaseException:
        success=False
        if row is not None:
            with trace.lock:row["status"]="failed"
        raise
    finally:
        elapsed=time.monotonic()-started
        if row is not None:
            with trace.lock:row["latency_ms"]=round(elapsed*1000,3)
        provider_observed(service,success,elapsed)

def note_unpriced(service,model="unknown"):
    trace=_current.get()
    if trace:trace.begin(service,model)

def observe_answer(query,answer,docs,analysis):
    if not settings.EVAL_ENABLED:return
    try:
        result=quality(query,answer,docs,analysis)
        analysis["evaluation"]={**result,"method":"model-assisted presented claims; relevancy is lexical; missing metrics are unassessed"}
        trace=_current.get()
        if trace:
            trace.quality=result
            trace.route=analysis.get("route")
            trace.architecture=analysis.get("architecture",{}).get("selected")
            trace.grounding_status=analysis.get("grounding",{}).get("status")
    except Exception:logger.warning("Quality diagnostic unavailable")

class EvaluationStore:
    def __init__(self,path=None):
        self.path=str(path or settings.DB_DIR/"evaluation.db")
        with self.connect() as con:
            con.executescript("""CREATE TABLE IF NOT EXISTS query_metrics(id INTEGER PRIMARY KEY,created REAL NOT NULL,payload TEXT NOT NULL);
              CREATE TABLE IF NOT EXISTS benchmark_results(id INTEGER PRIMARY KEY,created REAL NOT NULL,message_id INTEGER NOT NULL,payload TEXT NOT NULL);
              CREATE INDEX IF NOT EXISTS query_metrics_created ON query_metrics(created);""")
    @contextmanager
    def connect(self):
        con=sqlite3.connect(self.path,timeout=3)
        con.row_factory=sqlite3.Row
        try:
            with con:yield con
        finally:con.close()
    def record(self,payload):
        with self.connect() as con:
            con.execute("INSERT INTO query_metrics(created,payload) VALUES(?,?)",(time.time(),json.dumps(payload,allow_nan=False)))
            con.execute("DELETE FROM query_metrics WHERE id NOT IN (SELECT id FROM query_metrics ORDER BY id DESC LIMIT ?)",(settings.EVAL_MAX_REQUESTS,))
    def save_benchmark(self,message_id,payload):
        with self.connect() as con:
            cursor=con.execute("INSERT INTO benchmark_results(created,message_id,payload) VALUES(?,?,?)",(time.time(),message_id,json.dumps(payload,allow_nan=False)))
            key=cursor.lastrowid
            con.execute("DELETE FROM benchmark_results WHERE id NOT IN (SELECT id FROM benchmark_results ORDER BY id DESC LIMIT ?)",(settings.EVAL_MAX_BENCHMARKS,))
        return key
    def benchmarks(self,limit=100):
        with self.connect() as con:
            return [{"id":r["id"],"created":r["created"],"message_id":r["message_id"],**json.loads(r["payload"])} for r in con.execute("SELECT * FROM benchmark_results ORDER BY id DESC LIMIT ?",(limit,))]
    def summary(self,hours=24):
        with self.connect() as con:
            rows=[json.loads(r[0]) for r in con.execute("SELECT payload FROM query_metrics WHERE created>=? ORDER BY id DESC LIMIT ?",(time.time()-hours*3600,settings.EVAL_MAX_REQUESTS))]
        return summarize(rows)
    def recent(self,limit=100):
        with self.connect() as con:
            return [{"id":r["id"],"created":r["created"],**json.loads(r["payload"])} for r in con.execute("SELECT * FROM query_metrics ORDER BY id DESC LIMIT ?",(limit,))]

def aggregate(values,decimals=6):
    values=[v for v in values if v is not None and finite(v)]
    return {"mean":round(mean(values),decimals) if values else None,"samples":len(values)}

def percentile(values,p):
    values=sorted(v for v in values if finite(v))
    return values[max(0,math.ceil(p*len(values))-1)] if values else None

def summarize(rows):
    ok=[r for r in rows if r["status"]=="success"]
    timings=[r["latency_ms"] for r in ok]
    ttft=[r["ttft_ms"] for r in ok if r["ttft_ms"] is not None]
    providers={}
    for row in rows:
        for service,timing in row.get("provider_timings_ms",{}).items():
            providers.setdefault(service,[]).append(timing.get("total_ms"))
    return {"requests":len(rows),"successful":len(ok),"failed":len(rows)-len(ok),
            "p95_latency_ms":percentile(timings,.95),"latency_ms":aggregate(timings),
            "ttft_ms":aggregate(ttft),"p95_ttft_ms":percentile(ttft,.95),
            "provider_latency_ms":{service:{"mean_ms":aggregate(values)["mean"],"p95_ms":percentile(values,.95),"samples":len([value for value in values if finite(value)])} for service,values in providers.items()},
            "cost_per_query_usd":aggregate([r.get("cost_per_query_usd") for r in ok],10),
            "known_cost_subtotal_usd":round(sum(r.get("known_cost_usd",0) for r in rows),10),
            "provider_calls":sum(r.get("provider_calls",0) for r in rows),
            "priced_calls":sum(r.get("priced_calls",0) for r in rows),
            "grounding_outcomes":{key:sum(r.get("grounding_status")==key for r in ok) for key in sorted({r["grounding_status"] for r in ok if r.get("grounding_status")})},
            "quality":{key:aggregate([r.get("quality",{}).get(key) for r in ok]) for key in QUALITY_KEYS}}

def benchmark_summary(rows):
    # Avoid combining different K or identifier granularities into one MRR.
    groups={}
    for row in rows:
        name=row["id_kind"]+":"+str(row["k"])
        groups.setdefault(name,[]).append(row)
    output=[]
    for values in groups.values():
        metrics={}
        for key in BENCHMARK_KEYS:
            method_values={}
            for row in values:
                value=row["metrics"].get(key)
                if value is not None:
                    method_values.setdefault(row.get("methods",{}).get(key,"unknown"),[]).append(value)
            breakdown={method:aggregate(scores) for method,scores in method_values.items()}
            # Human judgments and proxy/reviewer metrics are not interchangeable.
            metrics[key]={**aggregate([r["metrics"].get(key) for r in values]),"by_method":breakdown}
            if len(breakdown)>1:metrics[key]["mean"]=None
        output.append({"id_kind":values[0]["id_kind"],"k":values[0]["k"],"samples":len(values),"metrics":metrics})
    return output

class QueryMonitoringMiddleware:
    """ASGI-level timing includes planning, generation, SSE and persistence."""
    def __init__(self,app):self.app=app
    async def __call__(self,scope,receive,send):
        if (not settings.EVAL_ENABLED or scope["type"]!="http" or scope.get("method")!="POST"
            or scope.get("path") not in {"/api/v1/query","/api/v1/query/stream"}):
            return await self.app(scope,receive,send)
        trace=QueryTrace(scope["path"].endswith("/stream"));token=_current.set(trace)
        status=None;done=False;failed=False;pending=b""
        async def instrumented(message):
            nonlocal status,done,failed,pending
            if message["type"]=="http.response.start":status=message["status"]
            elif message["type"]=="http.response.body":
                if trace.stream:
                    pending+=message.get("body",b"")
                    while b"\n" in pending:
                        line,pending=pending.split(b"\n",1)
                        if line.startswith(b"data:"):
                            raw=line[5:].strip()
                            if raw==b"[DONE]":done=True
                            else:
                                try:event=json.loads(raw)
                                except (ValueError,UnicodeError):continue
                                if isinstance(event,dict):
                                    if event.get("type")=="token" and event.get("content") and trace.first is None:trace.first=time.perf_counter()
                                    if event.get("type")=="error":failed=True
                    if len(pending)>2_000_000:pending=b""
                elif not message.get("more_body",False):done=True
            await send(message)
        try:
            await self.app(scope,receive,instrumented)
        except BaseException:
            failed=True
            raise
        finally:
            _current.reset(token)
            if status is None or status>=500 or 200<=status<300:
                success=bool(status and 200<=status<300 and done and not failed)
                trace.status="success" if success else "failed" if failed or (status and status>=500) else "incomplete"
                try:
                    payload=trace.payload(success)
                    await asyncio.to_thread(lambda:EvaluationStore().record(payload))
                except Exception:logger.warning("Evaluation telemetry unavailable")
