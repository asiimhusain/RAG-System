"""Local persistent conversational memory, isolated from document evidence."""
from collections import Counter
import json
import math
import re
from app.config import settings
from app.core.hybrid_retrieval import terms, expand_query
from app.core.provider_keys import embedding_api_keys

# Avoid promoting common secret-like messages into a second persistent store.
SENSITIVE=re.compile(r"(?i)\b(?:password|passwd|api[_ -]?key|access[_ -]?token|secret[_ -]?key|private[_ -]?key|otp|one.time.password|bearer|credit.card|aadhaar)\b|sk-[a-zA-Z0-9_-]{12,}|-----BEGIN [A-Z ]+PRIVATE KEY-----")


def preference_from(query):
    m=re.fullmatch(r"\s*(?:please\s+)?remember\s+(?:that\s+)?(I prefer\b.+|my preference is\b.+|I like\b.+|my preferred\b.+)[.!]?\s*",query,re.I|re.S)
    if not m:return None
    value=" ".join(m[1].split())[:500]
    return value if value and not SENSITIVE.search(value) else None


def safe_excerpt(text,limit):
    if SENSITIVE.search(text):return ""
    return " ".join(text.split())[:limit]


def title_for(query):
    clean=re.sub(r"\s+"," ",query).strip()
    clean=re.sub(r"^(?:please\s+)?(?:can you|could you|would you|tell me about|explain to me|what is|what are|how to|how do I)\s+","",clean,flags=re.I)
    clean=clean.strip(" ?.!")
    if not clean:return "Untitled chat"
    if SENSITIVE.search(clean):return "Private conversation"
    if len(clean)>75:
        clean=clean[:75].rsplit(" ",1)[0] or clean[:75]
    return clean[0].upper()+clean[1:]


def features(text):
    # Concept expansion and stem variants are local, no chat text goes to an
    # embedding service unless explicitly enabled by server configuration.
    tokens=terms(expand_query(text))
    counts=Counter(tokens)
    return {key:1+math.log(v) for key,v in counts.items() if len(key)>1}


def cosine(a,b):
    dot=sum(v*b.get(k,0) for k,v in a.items())
    denom=math.sqrt(sum(v*v for v in a.values())*sum(v*v for v in b.values()))
    return dot/denom if denom else 0.0


def clip_utf8(text,size):
    return text.encode("utf-8")[:max(0,size)].decode("utf-8",errors="ignore")


class MemoryContext(list):
    """History with an explicit memory side channel, never document sources."""
    def __init__(self,history=(),memory="",trace=None):
        super().__init__(history)
        self.memory=memory
        self.trace=trace or {}


def rank_episodes(query,items,session_id,limit):
    q=features(query)
    scores=[]
    explicit_recall=recall_request(query)=="episodes" or bool(re.search(r"\b(?:remember|previous chat|last time|earlier conversation|we discussed)\b",query,re.I))
    for item in items:
        if item["kind"]!="episode":continue
        similarity=cosine(q,features(item["text"]+" "+item.get("response","")[:250]))
        if similarity<.08 and not explicit_recall:continue
        scores.append((similarity+(0.03 if item.get("session_id")==session_id else 0),item))
    return [item for _,item in sorted(scores,key=lambda pair:(-pair[0],-pair[1]["id"]))[:limit]]


async def semantic_rank(query,items,session_id,db,embedder=None,allow_remote=True):
    """Optional dense remote embeddings, isolated from the document collection.

    Persistent cached vectors are keyed by embedding model and memory ID.
    Defaults to local concept relevance, with an honest fallback trace.
    """
    selected=rank_episodes(query,items,session_id,settings.MEMORY_RECALL_ITEMS)
    if not allow_remote or not settings.MEMORY_REMOTE_EMBEDDINGS or not embedding_api_keys() or SENSITIVE.search(query):return selected,"local_concept_similarity"
    import asyncio
    import numpy as np
    from app.core.hybrid_retrieval import unit
    try:
        owned=embedder is None
        if owned:
            from app.core.vector_store import JinaEmbeddings
            embedder=JinaEmbeddings(settings.JINA_API_KEY,settings.EMBEDDING_MODEL)
        candidates=[i for i in items if i["kind"]=="episode"][:settings.MEMORY_DENSE_CANDIDATES]
        if not candidates:return selected,"local_concept_similarity"
        cached=await asyncio.to_thread(db.memory_vectors,[i["id"] for i in candidates],settings.EMBEDDING_MODEL)
        missing=[i for i in candidates if i["id"] not in cached]
        if missing:
            vectors=await asyncio.wait_for(embedder.aembed_documents([i["text"] for i in missing]),settings.MEMORY_EMBED_TIMEOUT)
            if len(vectors)!=len(missing):raise ValueError("invalid memory embeddings")
            for i,v in zip(missing,vectors):
                arr=np.asarray(v,dtype=float)
                if arr.ndim!=1 or not arr.size or not np.isfinite(arr).all() or np.linalg.norm(arr)==0:raise ValueError("invalid memory vector")
                cached[i["id"]]=v
            await asyncio.to_thread(db.save_memory_vectors,{i["id"]:cached[i["id"]] for i in missing},settings.EMBEDDING_MODEL)
        # Do not put chat queries into the shared document embedding cache.
        q=unit((await asyncio.wait_for(embedder.aembed_documents([query],task="retrieval.query"),settings.MEMORY_EMBED_TIMEOUT))[0])
        ranked=[]
        for i in candidates:
            v=unit(cached[i["id"]])
            if v.shape!=q.shape or not np.isfinite(v).all():continue
            score=float(np.dot(q,v))
            if score>=settings.MEMORY_DENSE_MIN_SIMILARITY:ranked.append((score,i))
        dense=[i for _,i in sorted(ranked,key=lambda pair:(-pair[0],-pair[1]["id"]))]
        combined={i["id"]:i for i in [*dense,*selected]}
        return list(combined.values())[:settings.MEMORY_RECALL_ITEMS],"dense_plus_local"
    except Exception:
        return selected,"local_fallback"
    finally:
        if 'owned' in locals() and owned and embedder is not None:
            await embedder.async_client.aclose()
            embedder.client.close()


async def build_context(db,session_id,query,mode="auto",allow_remote=True):
    import asyncio
    if not settings.MEMORY_ENABLED or mode=="off":
        return MemoryContext(trace={"mode":"off","recent_messages":0,"recalled_items":0,"summary_used":False,"preferences_used":0})
    state=await asyncio.to_thread(db.memory_settings)
    if not state["enabled"]:
        return MemoryContext(trace={"mode":"off","recent_messages":0,"recalled_items":0,"summary_used":False,"preferences_used":0})
    global_scope=mode=="global" or (mode=="auto" and state["cross_session"])
    recent,items,summary=await asyncio.to_thread(db.memory_snapshot,session_id,global_scope)
    # Retain the most recent complete turns first, using a real UTF-8 budget.
    budget=settings.MEMORY_CONTEXT_BYTES
    reserved=min(budget//2,settings.MEMORY_SUMMARY_BYTES+2500)
    recent_budget=budget-reserved
    history=[];used=0
    # Prefer the user question in each pair before letting a long assistant
    # reply consume the remaining budget. This preserves antecedents.
    groups=[]
    for m in recent:
        if m["role"]=="user" or not groups:groups.append([m])
        else:groups[-1].append(m)
    for group in reversed(groups):
        if any(SENSITIVE.search(m['content']) for m in group):continue
        remaining=recent_budget-used
        if remaining<=0:break
        pieces=[]
        for index,m in enumerate(group):
            left=recent_budget-used
            if left<=0:break
            cap=min(1200 if m["role"]=="user" else 1600,left)
            text=clip_utf8(m["content"],cap)
            if not text:continue
            pieces.append({"id":m["id"],"role":m["role"],"content":text})
            used+=len(text.encode("utf-8"))
        history[0:0]=pieces
    recent_ids={m["id"] for m in history}
    older=[i for i in items if i.get("source_message_id") not in recent_ids]
    recalled,method=await semantic_rank(query,older,session_id,db,allow_remote=allow_remote)
    # Older same-session summary entries can resolve follow-ups. Cross-session
    # excerpts are supplied separately, never as the immediate conversational subject.
    summary_ids={i["id"] for i in older if i.get("session_id")==session_id}
    summary_entries=[i for i in summary if i.get("id") in summary_ids]
    pref=[i for i in items if i["kind"]=="preference"]
    parts=[]; memory_used=0
    def add(label,text,limit):
        nonlocal memory_used
        available=min(limit,budget-used-memory_used)
        if available<=len(label.encode("utf-8"))+2:return False
        line=label+": "+clip_utf8(text,available-len(label.encode("utf-8"))-3)
        if line.endswith(": "):return False
        parts.append(line);memory_used+=len(line.encode("utf-8"))+1
        return True
    prefs_used=0
    for item in pref[:10]:
        if add("User-saved preference",item["text"],500):prefs_used+=1
    remembered=[]
    for item in recalled:
        line=item["text"]+(" | Earlier assistant reply (unverified): "+item["response"] if item.get("response") else "")
        if add("Earlier conversation" if item.get("session_id")!=session_id else "Earlier turn",line,900):remembered.append(item)
    summary_used=False
    for item in summary_entries[-5:]:
        if item["id"] not in {x["id"] for x in remembered} and add("Conversation summary (user request)",item["text"],min(500,settings.MEMORY_SUMMARY_BYTES)):
            summary_used=True
    # Give local follow-up rewriting only real same-session earlier user turns.
    prior={i["id"]:i for i in older if i.get("session_id")==session_id and i.get("source_message_id")}
    planner_items={i["id"]:i for i in remembered if i.get("session_id")==session_id and i.get("source_message_id")}
    for item in summary_entries[-5:]:
        if item["id"] in prior:planner_items[item["id"]]=prior[item["id"]]
    historical=[{"id":i["source_message_id"],"role":"user","content":clip_utf8(i["text"],500)} for i in planner_items.values()]
    # Planner context is separate and bounded, generation uses history + memory.
    context=MemoryContext(history,"\n".join(parts),{
        "mode":"global" if global_scope else "session","recent_messages":len(history),"recalled_items":len(remembered),
        "preferences_used":prefs_used,"summary_used":summary_used,"retrieval_method":method,
        "context_bytes":used+memory_used,"budget_bytes":budget,
        "recalled_memory_ids":[i["id"] for i in remembered],
    })
    context.planner_history=[*sorted(historical,key=lambda m:m["id"]),*history]
    context.recalled=[i["text"] for i in remembered]
    context.preferences=[i["text"] for i in pref[:10]]
    return context

def recall_request(query):
    if re.search(r"^\s*(?:what are|list|show)\s+(?:me\s+)?my\s+(?:saved\s+)?preferences\b",query,re.I):return "preferences"
    if re.search(r"^\s*(?:what (?:did we discuss|do you remember|did i ask)|(?:please )?recall (?:our|my|the) (?:earlier|previous|past|last) (?:chat|conversation|discussion))\b",query,re.I):return "episodes"
    return None


def recall_answer(context,kind):
    if context.trace.get("mode")=="off":return "Memory is disabled for this request."
    if kind=="preferences":
        items=getattr(context,"preferences",[])
        return "Your saved preferences:\n"+"\n".join("- "+v for v in items) if items else "No saved preferences."
    items=getattr(context,"recalled",[])
    if not items:items=[m["content"] for m in context if m.get("role")=="user"][-3:]
    if not items:
        return "No relevant conversation memory in the selected scope. You can choose Include earlier chats to recall saved episodes from other conversations."
    return "Earlier user requests I can recall (conversation history, not verified document facts):\n"+"\n".join("- "+v for v in items)
