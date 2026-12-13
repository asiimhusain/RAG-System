"""Bounded process-local caches, routing and latency budgets. No private data on disk."""
import hashlib
import json
import re
import time
import threading
from collections import OrderedDict
from copy import deepcopy
from contextvars import ContextVar

selected_model=ContextVar("selected_generation_model",default=None)
selected_profile=ContextVar("selected_research_profile",default=("balanced",False))
from app.config import settings

def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,default=str,separators=(",",":")).encode()).hexdigest()

class TTLCache:
    def __init__(self):
        self.data=OrderedDict()
        self.lock=threading.RLock()
        self.hits=self.misses=0
    def get(self,key):
        with self.lock:
            row=self.data.get(key)
            if row and time.monotonic()-row[0]<settings.PERF_CACHE_TTL_SECONDS:
                self.data.move_to_end(key);self.hits+=1
                return deepcopy(row[1])
            self.data.pop(key,None);self.misses+=1
            return None
    def put(self,key,value):
        with self.lock:
            self.data[key]=(time.monotonic(),deepcopy(value));self.data.move_to_end(key)
            while len(self.data)>settings.PERF_CACHE_ENTRIES:self.data.popitem(last=False)
    def clear(self):
        with self.lock:self.data.clear()
    def stats(self):
        with self.lock:return {"entries":len(self.data),"hits":self.hits,"misses":self.misses}

retrieval_cache=TTLCache()
rerank_cache=TTLCache()
response_cache=TTLCache()

def invalidate_knowledge():
    retrieval_cache.clear();response_cache.clear()

def canonical_intent(query):
    # Deliberately conservative equivalence: question wrappers, case and a final
    # question mark. Preserve order, numbers, negations, punctuation and identifiers.
    q=" ".join(query.strip().split())
    q=re.sub(r"^(?:please |could you (?:please )?|can you (?:please )?)","",q,flags=re.I)
    q=re.sub(r"^(?:tell me |explain to me )(?=(?:what|where|when|who|why|how|which)\b)","",q,flags=re.I)
    q=re.sub(r"^what.s ", "what is ", q, flags=re.I) if q.lower().startswith("what's ") else q
    q=q.rstrip("?").strip()
    return q[:1].lower()+q[1:] if re.match(r"^(?:what|where|when|who|why|how|which|is|are|does|do|can)\b",q,re.I) else q

def response_key(req,plan,docs,history,analysis):
    from app.core.memory import SENSITIVE
    from app.core.grounding import time_sensitive
    if (not settings.PERF_CACHE_ENABLED or not settings.PERF_RESPONSE_CACHE or not settings.GROUNDING_ENABLED
        or plan.route!="documents" or plan.direct_answer() is not None or not docs
        or req.memory_mode!="off" or history or getattr(history,"memory","")
        or getattr(req,"regenerate",False) or analysis.get("agent") or SENSITIVE.search(req.query)
        or time_sensitive(req.query)):
        return None
    # Use identical retrieved evidence (including citations, dates and provenance).
    from app.core.security import identity
    return digest([identity().namespace,settings.SECURITY_PII_MASKING,settings.SECURITY_PROMPT_SCREEN,canonical_intent(req.query),canonical_intent(plan.standalone_query),
                   req.filters.model_dump(mode="json") if req.filters else None,req.architecture,
                   req.top_k,req.top_n,getattr(req,"research_mode","balanced"),getattr(req,"response_style","balanced"),getattr(req,"generation_model",None),getattr(req,"document_ids",[]),getattr(req,"compare_documents",False),docs,settings.GENERATION_MODEL,settings.PERF_MODEL_PRICES,
                   settings.PERF_FALLBACK_MODELS,settings.PERF_ECONOMY_MODEL,settings.PERF_CONTEXT_WINDOW,settings.GROUNDING_MAX_REVISIONS,
                   settings.GROUNDING_MAX_CLAIMS,settings.PERF_MAX_OUTPUT_TOKENS])

def token_estimate(messages):
    # UTF-8 byte-based estimate, not provider tokenizer accounting.
    return sum(max(1,(len(str(m.get("content","")).encode("utf-8"))+2)//3)+8 for m in messages)

def token_budget(query,docs,messages,baseline):
    from app.core.hybrid_retrieval import complex_query
    requested=baseline
    if complex_query(query) or len(docs)>=5:requested=max(requested,1100)
    if re.search(r"\b(briefly|one sentence|concise|short answer)\b",query,re.I):requested=min(requested,300)
    remaining=settings.PERF_CONTEXT_WINDOW-token_estimate(messages)
    if remaining<128:raise ValueError("Estimated prompt exceeds configured context window; narrow the request or select a larger context window.")
    return min(requested,settings.PERF_MAX_OUTPUT_TOKENS,remaining)

def configured_models():
    return list(dict.fromkeys(m.strip() for m in [settings.GENERATION_MODEL,settings.PERF_ECONOMY_MODEL,*settings.PERF_FALLBACK_MODELS.split(",")] if m and m.strip()))

def model_candidates(payload,allow_economy=False):
    if selected_model.get():return [selected_model.get()]
    primary=settings.GENERATION_MODEL
    fallback=[m.strip() for m in settings.PERF_FALLBACK_MODELS.split(",") if m.strip()]
    models=[primary]
    if allow_economy and settings.PERF_ECONOMY_MODEL:
        economy=settings.PERF_ECONOMY_MODEL
        # Only choose cheaper when explicit owner supplied price data for both.
        try:
            prices=json.loads(settings.PERF_MODEL_PRICES)
            n=token_estimate(payload["messages"]);out=payload["max_tokens"]
            def cost(m):
                p=prices[m];a,b=float(p["input"]),float(p["output"])
                if not (0<=a<1e6 and 0<=b<1e6):raise ValueError()
                return (a*n+b*out)/1e6
            if cost(economy)<cost(primary):models=[economy,primary]
        except (KeyError,ValueError,TypeError,OverflowError):pass
    candidates=list(dict.fromkeys(models+fallback))[:4]
    if selected_profile.get()[0]=="fast" and len(candidates)>1:
        order={model:index for index,model in enumerate(candidates)}
        candidates.sort(key=lambda model:(latency.estimate("stream_ttft:"+model) is None,
                                          latency.estimate("stream_ttft:"+model) or 0,
                                          order[model]))
    return candidates

def retryable(exc):
    import httpx
    return isinstance(exc,(httpx.TimeoutException,httpx.NetworkError)) or (isinstance(exc,httpx.HTTPStatusError) and exc.response.status_code in {408,429,500,502,503,504})

class AdaptiveTimeout:
    def __init__(self):
        self.values={};self.lock=threading.Lock()
    def budget(self,name,maximum,minimum=0.5):
        with self.lock:average=self.values.get(name)
        return maximum if average is None else min(maximum,max(minimum,average*3+0.25))
    def observe(self,name,elapsed):
        with self.lock:
            old=self.values.get(name,elapsed);self.values[name]=old*.8+elapsed*.2
    def failure(self,name,maximum):
        with self.lock:self.values[name]=maximum
    def estimate(self,name):
        with self.lock:return self.values.get(name)

latency=AdaptiveTimeout()

def connection_limits():
    import httpx
    return httpx.Limits(max_connections=settings.PERF_MAX_CONNECTIONS,max_keepalive_connections=min(settings.PERF_KEEPALIVE_CONNECTIONS,settings.PERF_MAX_CONNECTIONS),keepalive_expiry=30)
