"""Source-grounded answer guard. Validates source IDs, quotes, and claim coverage.

The model's entailment review is fallible; the local checks are deterministic.
No confidence numbers are presented as empirically calibrated probabilities.
"""
from __future__ import annotations
from datetime import date, datetime, timezone
from itertools import combinations
import re
from app.config import settings
from app.core.hybrid_retrieval import terms,expand_query
from app.core.multimodal import source_locator

CITATION=re.compile(r"\[S(\d{1,6})\]",re.I)
NUMBER=re.compile(r"(?<![\w])[-+]?\d+(?:,\d{3})*(?:\.\d+)?(?:%|\b)")
RESUME_TERMS=re.compile(r"\b(?:resume|r\u00e9sum\u00e9|cv|curriculum vitae)\b",re.I)
RESUME_EVALUATION_TERMS=re.compile(r"\b(?:rate|rating|rated|score|scoring|scored|evaluate|evaluation|assess\w*|review|suitable|fit|how good)\b",re.I)
SUBJECTIVE_RESUME_SCORE=re.compile(r"\bestimated\s+resume\s+(?:score|rating)\s*:\s*(?:100|[1-9]?\d)\s*(?:/|out of)\s*100\b",re.I)
NOISE=set("what which when where how why tell give explain describe about according document documents source sources knowledge base file files please summary summarize current latest recent updated information many much detail details compare relationship report answer".split())
REFUSAL="I couldn't verify a supported answer from the available knowledge-base evidence. Please provide a more relevant source or clarify the question."


def concepts(text):
    return {w for w in terms(expand_query(text)) if len(w)>1 and w not in NOISE}


def normalized(text):
    return " ".join(str(text).split())


def resume_evaluation_requested(query):
    """Recognize explicit requests to assess a resume or CV."""
    return bool(RESUME_TERMS.search(str(query)) and RESUME_EVALUATION_TERMS.search(str(query)))


def source_id(doc):
    return doc.get("metadata",{}).get("citation_id")


def response_budget(query,docs):
    if re.search(r"\b(?:briefly|concise|short answer|one sentence|in short|summary in \d+)\b",query,re.I):return 300
    if re.fullmatch(r"\s*who is [^?!.]{1,80}[?.!]?\s*",query,re.I):return 500
    if re.fullmatch(r"\s*(?:(?:please|can you|could you)\s+)?tell me about\s+[\w][\w .'-]{0,79}[?.!]?\s*",query,re.I):return 950
    if re.search(r"\b(?:detailed|comprehensive|step.by.step|in depth|compare|analy[sz]e|all details|explain)\b",query,re.I) or len(docs)>=5:return 1100
    return 650 if len(query.split())>7 or len(docs)>1 else 400


def parse_doc_date(value):
    try:
        s=str(value)
        if len(s)!=8:return None
        return date(int(s[:4]),int(s[4:6]),int(s[6:]))
    except (ValueError,TypeError):return None


def time_sensitive(query):
    return bool(re.search(r"\b(?:current|latest|recent|up.to.date|today|now|updated)\b",query,re.I)) and not bool(re.search(r"\b(?:as of|before|between|during)\s+\d{4}",query,re.I))


def prepare_evidence(query,documents,now=None):
    now=now or datetime.now(timezone.utc).date()
    q=concepts(query);sources=[];rejected=0
    for doc in documents:
        text=doc.get("content","")
        if not isinstance(text,str) or not text.strip():rejected+=1;continue
        m=dict(doc.get("metadata",{}))
        matches=q.intersection(concepts(text))
        coverage=len(matches)/max(1,len(q))
        score=doc.get("score")
        # RRF is ranking-relative, not a confidence probability; do not filter
        # semantic matches purely by absent exact words (especially multilingual).
        weak_rerank=m.get("score_type")=="reranker_relevance" and isinstance(score,(int,float)) and score<settings.GROUNDING_MIN_RERANK_SCORE
        if weak_rerank and not matches:rejected+=1;continue
        reliability="strong" if m.get("evidence_type") in {"sql_result","calculator_result","document_catalog"} else "review" if m.get("quality_status") in {"poor","needs_review"} or m.get("evidence_type") in {"visual_description","ocr","transcript"} else "ordinary"
        date_value=parse_doc_date(m.get("document_date"))
        freshness="not_requested"
        if time_sensitive(query):
            freshness=("live_retrieval_date_unknown" if m.get("evidence_type")=="web_page" and m.get("retrieved_at") else "unknown_date") if date_value is None else "older_than_threshold" if (now-date_value).days>settings.GROUNDING_STALE_DAYS else "future_date" if date_value>now else "dated"
        m.update(citation_id=f"S{len(sources)+1}",evidence_quality=reliability,
                 lexical_relevance=round(coverage,3),freshness=freshness)
        sources.append({**doc,"metadata":m})
    # A tool-derived calculation cannot outlive the evidence for its inputs
    # if relevance filtering rejected that evidence.
    while True:
        ids={s["metadata"].get("agent_evidence_id") for s in sources if s["metadata"].get("agent_evidence_id")}
        valid=[s for s in sources if set(s["metadata"].get("agent_input_ids",[]))<=ids]
        if len(valid)==len(sources):break
        rejected+=len(sources)-len(valid);sources=valid
    for i,s in enumerate(sources,1):s["metadata"]["citation_id"]=f"S{i}"
    all_terms=set().union(*(concepts(s["content"]) for s in sources)) if sources else set()
    coverage=len(q.intersection(all_terms))/max(1,len(q))
    return sources,{"retrieved":len(documents),"accepted":len(sources),"rejected":rejected,
                   "lexical_coverage":round(coverage,3),"relevance_kind":"lexical diagnostic plus low reranker rejection; semantic matches retained",
                   "freshness_warnings":[source_id(s) for s in sources if s["metadata"]["freshness"] in {"unknown_date","older_than_threshold","future_date","live_retrieval_date_unknown"}]}


SECTION_LABELS = frozenset("overview|skills|technical skills|experience|professional experience|projects|key projects|education|background|early life|major contributions|key points|steps|examples|comparison|results|requirements|recommendations|limitations|next steps|conclusion".split("|"))


def claims_from(answer):
    # Keep citation blocks following punctuation with the preceding sentence.
    lines=[]
    raw_lines=answer.splitlines()
    table_separator=re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$")
    for index,line in enumerate(raw_lines):
        stripped=line.strip()
        # Markdown table labels and alignment markers describe the layout,
        # not factual claims. Data rows remain subject to normal verification.
        if table_separator.fullmatch(stripped):continue
        if "|" in stripped and index+1<len(raw_lines) and table_separator.fullmatch(raw_lines[index+1].strip()):continue
        line=re.sub(r"^\s*(?:[-*+]\s+|\d+[.)]\s+)","",line).strip()
        heading=re.fullmatch(r"#{1,6}\s+(.+?)\s*#*",line)
        if heading and heading.group(1).strip().casefold() in SECTION_LABELS:continue
        line=re.sub(r"^#{1,6}\s+","",line)
        if not line or re.fullmatch(r"[-*_\s]+",line):continue
        if re.fullmatch(r"(?i)\*{0,2}(?:answer|summary|overview|key points|conclusion|details|findings)\*{0,2}:?",line):continue
        for part in re.split(r"(?<=[.!?])\s+(?!\[S\d+\])|(?<=\])\s+(?=[A-Z][a-z])",line):
            part=part.strip()
            if not part:continue
            if CITATION.fullmatch(part) and lines:lines[-1]+=" "+part
            else:lines.append(part)
    return [{"id":i+1,"text":s} for i,s in enumerate(lines)]


def quotes_valid(entries,source_map):
    if not isinstance(entries,list) or not entries or len(entries)>8:return []
    checked=[]
    for item in entries:
        if not isinstance(item,dict):return []
        sid=item.get("source");quote=item.get("quote")
        if not isinstance(sid,str) or sid not in source_map or not isinstance(quote,str) or not 8<=len(normalized(quote))<=900:return []
        if normalized(quote) not in normalized(source_map[sid]["content"]):return []
        checked.append({"source":sid,"quote":quote})
    return checked


def numeric_tokens(text):
    text=CITATION.sub("",text)
    return {m.group().replace(",","").lstrip("+") for m in NUMBER.finditer(text)}


def claim_numeric_tokens(text,query):
    # Only an explicitly labeled estimate on a resume-evaluation request is
    # subjective. Keep all other numbers subject to the normal source check.
    if resume_evaluation_requested(query):
        plain=re.sub(r"[*_`]", "", text)
        plain=SUBJECTIVE_RESUME_SCORE.sub("",plain,count=1)
        return numeric_tokens(plain)
    return numeric_tokens(text)


def validate_review(answer,claims,review,sources,query=""):
    source_map={source_id(d):d for d in sources}
    agent_ids={d["metadata"].get("agent_evidence_id"):source_id(d) for d in sources if d["metadata"].get("agent_evidence_id")}
    valid_ids=set(source_map)
    all_citations={f"S{int(n)}" for n in CITATION.findall(answer)}
    # Non-canonical/unknown citation references must not survive the guard.
    invalid=sorted(all_citations-valid_ids)
    if re.search(r"\[S\d{7,}\]",answer,re.I):invalid.append("oversized citation")
    if any(n!=str(int(n)) for n in CITATION.findall(answer)) or re.search(r"\[s\d+\]",answer):invalid.append("noncanonical citation")
    result={"valid":False,"claims":[],"invalid_citations":invalid,"missing_information":[],"conflicts":[],"unverified_claims":len(claims)}
    if not isinstance(review,dict) or not isinstance(review.get("claims"),list):return result
    estimated_scores=SUBJECTIVE_RESUME_SCORE.findall(re.sub(r"[*_`]", "", answer)) if resume_evaluation_requested(query) else []
    rows=review["claims"]
    if any(not isinstance(row,dict) or type(row.get("id")) is not int for row in rows):return result
    ids=[row["id"] for row in rows]
    if len(ids)!=len(set(ids)) or set(ids)!={c["id"] for c in claims}:return result
    by_id={row["id"]:row for row in rows}
    for claim in claims:
        row=by_id[claim["id"]]
        status=row.get("status")
        evidence=quotes_valid(row.get("evidence"),source_map)
        cited={f"S{int(n)}" for n in CITATION.findall(claim["text"])}
        quoted={item["source"] for item in evidence}
        numeric=claim_numeric_tokens(claim["text"],query if len(estimated_scores)==1 else "")
        evidence_numbers=set().union(*(numeric_tokens(e["quote"]) for e in evidence)) if evidence else set()
        # Source location numbers are allowed only for explicit locator claims.
        if re.search(r"\b(?:page|slide|version|date|as of|row|line)\b",claim["text"],re.I):
            for sid in quoted:evidence_numbers.update(numeric_tokens(source_locator(source_map[sid]["metadata"])))
        # Derived calculations must cite their original observed operands
        # along with the arithmetic result, not merely the final number.
        dependencies=set()
        for sid in quoted:
            dependencies.update(agent_ids.get(v) for v in source_map[sid]["metadata"].get("agent_input_ids",[]))
        verified=(dependencies<=cited and status=="supported" and bool(evidence) and bool(cited) and cited==quoted and numeric<=evidence_numbers)
        result["claims"].append({"id":claim["id"],"text":claim["text"],"status":"supported" if verified else "contradicted" if status=="contradicted" and evidence else "unsupported",
                                 "evidence":evidence if verified or status=="contradicted" else [],"citation_valid":bool(cited and cited==quoted),
                                 "numeric_match":numeric<=evidence_numbers})
    missing=review.get("missing_information",[])
    if isinstance(missing,list):result["missing_information"]=[str(x)[:250] for x in missing[:8] if isinstance(x,str)]
    conflicts=review.get("contradictions",[])
    if isinstance(conflicts,list):
        for row in conflicts[:5]:
            if not isinstance(row,dict):continue
            ev=quotes_valid(row.get("evidence"),source_map)
            if len({x["source"] for x in ev})>=2:result["conflicts"].append({"kind":"model_flagged_possible_conflict","evidence":ev})
    result["unverified_claims"]=sum(c["status"]!="supported" for c in result["claims"])
    result["valid"]=bool(claims) and not invalid and result["unverified_claims"]==0
    return result


def repair_reviewed_citations(answer,claims,review,sources,query=""):
    """Repair only references for claims the reviewer independently supported.

    The normal validator still checks every claim, source quote, dependency
    and number. Never repair unknown or malformed citation IDs.
    """
    original=validate_review(answer,claims,review,sources,query)
    if original["valid"] or original["invalid_citations"] or not claims:
        return answer,original
    if not isinstance(review,dict) or not isinstance(review.get("claims"),list):
        return answer,original
    rows=review["claims"]
    if any(not isinstance(r,dict) or type(r.get("id")) is not int for r in rows):
        return answer,original
    if len(rows)!=len(claims) or {r["id"] for r in rows}!={c["id"] for c in claims}:
        return answer,original
    by_id={r["id"]:r for r in rows}
    source_map={source_id(d):d for d in sources}
    repaired=[]
    for c in claims:
        row=by_id[c["id"]]
        quotes=quotes_valid(row.get("evidence"),source_map)
        if row.get("status")!="supported" or not quotes:
            repaired.append(c["text"]);continue
        refs=list(dict.fromkeys(q["source"] for q in quotes))
        cited={f"S{int(n)}" for n in CITATION.findall(c["text"])}
        if cited==set(refs):
            repaired.append(c["text"])
        else:
            repaired.append(CITATION.sub("",c["text"]).strip()+" "+"".join(f"[{sid}]" for sid in refs))
    # Replace the exact claim spans rather than rebuilding the response as
    # isolated paragraphs. Headings, lists and emphasis remain untouched.
    pieces=[];cursor=0
    for old,new in zip(claims,repaired):
        start=answer.find(old["text"],cursor)
        if start<0:break
        pieces.extend((answer[cursor:start],new))
        cursor=start+len(old["text"])
    else:
        pieces.append(answer[cursor:])
    candidate="".join(pieces) if len(pieces)==2*len(claims)+1 else "\n\n".join(repaired)
    candidate_claims=claims_from(candidate)
    if len(candidate_claims)!=len(claims) or any(
        normalized(CITATION.sub("",old["text"]))!=normalized(CITATION.sub("",new["text"]))
        for old,new in zip(claims,candidate_claims)
    ):
        return answer,original
    checked=validate_review(candidate,candidate_claims,review,sources,query)
    if checked["valid"] or checked["unverified_claims"]<original["unverified_claims"]:
        checked["citations_repaired"]=True
        return candidate,checked
    return answer,original


def local_conflicts(query,sources):
    # A conservative signal: same predicate words and different numeric values
    # or explicit negation. Different effective dates are temporal evolution,
    # not necessarily a contradiction.
    q=concepts(query);out=[]
    for left,right in combinations(sources[:8],2):
        lm,rm=left["metadata"],right["metadata"]
        if lm.get("document_date") and rm.get("document_date") and lm["document_date"]!=rm["document_date"]:continue
        for a in re.split(r"(?<=[.!?])\s+|\n",left["content"])[:8]:
            for b in re.split(r"(?<=[.!?])\s+|\n",right["content"])[:8]:
                if not 12<=len(a)<=500 or not 12<=len(b)<=500:continue
                at,bt=concepts(a),concepts(b);union=at|bt;common=at&bt
                if len(common)<3 or len(common)/max(1,len(union))<.6 or (q and not q.intersection(common)):continue
                an,bn=numeric_tokens(a),numeric_tokens(b)
                opposite=bool(re.search(r"\b(?:not|never|prohibited|cannot)\b",a,re.I)) != bool(re.search(r"\b(?:not|never|prohibited|cannot)\b",b,re.I))
                if (an and bn and an.isdisjoint(bn)) or opposite:
                    out.append({"kind":"possible_numeric_or_negation_conflict","evidence":[{"source":source_id(left),"quote":a.strip()},{"source":source_id(right),"quote":b.strip()}]})
                    break
            if len(out)>=3:return out
    return out


def identity_answer(query,sources):
    """Answer a named identity or overview question using an attributed source.

    This does not infer a person's identity from adjacent text or a similarity
    score. Only an exact named self-introduction or definition is eligible.
    """
    match=re.fullmatch(r"\s*(?:(?:who is)|(?:(?:please\s+)?(?:can|could) you tell me about)|(?:please\s+)?tell me about)\s+([\w][\w .'-]{0,79}?)\s*[?.!]?\s*",query,re.I)
    if not match:return None
    name=match.group(1).strip()
    if not 1<=len(name.split())<=6:return None
    name_pattern=r"\s+".join(re.escape(word) for word in name.split())
    pattern=re.compile(r"^(?:\d{1,5}:\s*)?(?:I(?:['\u2019]m| am)\s+(?P<self>"+name_pattern+r")\s*,\s*|(?P<third>"+name_pattern+r")\s+is\s+)(?P<description>.+)",re.I)
    candidates=[]
    for source in sources:
        if not source_id(source):continue
        if time_sensitive(query) and source["metadata"].get("freshness") in {"unknown_date","older_than_threshold","future_date"}:continue
        for sentence in re.split(r"(?<=[.!?])\s+|\n",source["content"]):
            found=pattern.search(sentence.strip())
            if not found:continue
            desc=found.group("description").strip()
            if not 12<=len(desc)<=420 or CITATION.search(desc):continue
            # Preserve the actual source's wording, including any qualifiers.
            subject=found.group("self") or found.group("third")
            # Prefer a direct identity or role over a list of skills.
            rank=0 if re.match(r"(?:a|an|the)\s+",desc,re.I) else 1
            # A noun-phrase self-introduction can be rendered in third person
            # without changing its meaning. Otherwise retain the verbatim quote.
            if found.group("third") or (rank==0 and not re.search(r"\b(?:I|me|my|mine|we|our|ours|us)\b",desc)):
                summary=f"{subject} is {desc} [{source_id(source)}]"
            else:
                summary=f'{subject} is described as \u201c{desc}\u201d [{source_id(source)}]'
            answer=f"### {subject} [{source_id(source)}]\n\n{summary}"
            candidates.append((rank,answer))
    return min(candidates,key=lambda item:item[0])[1] if candidates else None


async def recover_supported_answer(generator,query,sources,checked):
    """Re-review a concise subset independently, without unsupported context."""
    supported=[c["text"] for c in checked.get("claims",[]) if c["status"]=="supported"]
    if not supported:return None
    # A second review is essential: removing sentences can break attribution,
    # pronoun references, qualifiers or causality even for supported claims.
    identity=identity_answer(query,sources)
    candidate="\n\n".join(supported[:3] if identity else supported[:6])
    if identity:
        candidate=identity+"\n\n"+candidate
    claims=claims_from(candidate)
    try:review=await generator.grounding_review(query,candidate,claims,sources)
    except Exception:return None
    candidate,report=repair_reviewed_citations(candidate,claims,review,sources,query)
    if not report["valid"]:return None
    return candidate,report


def extractive_fallback(query,sources,coverage):
    q=concepts(query);choices=[]
    for d in sources:
        if d["metadata"].get("freshness") in {"unknown_date","older_than_threshold","future_date"} and time_sensitive(query):continue
        for text in re.split(r"(?<=[.!?])\s+|\n",d["content"]):
            t=text.strip()
            if not 12<=len(t)<=450:continue
            overlap=len(q.intersection(concepts(t)))
            if overlap>=max(1,min(2,len(q))):
                choices.append((overlap,source_id(d),t))
    if not choices or coverage<.25:return REFUSAL,"insufficient_evidence"
    picked=[];seen=set()
    for _,sid,t in sorted(choices,key=lambda x:(-x[0],x[1],x[2])):
        if sid in seen:continue
        # Quoted source text is explicitly not an independently validated answer.
        t=CITATION.sub("(source text citation marker)",t)
        picked.append(f'> {t} [{sid}]');seen.add(sid)
        if len(picked)>=3:break
    return "I could not verify a complete answer. These are relevant excerpts from the indexed sources:\n\n"+"\n\n".join(picked),"extractive_fallback"


def evidence_confidence(report,sources,retrieval,conflicts):
    # Do not confuse an LLM/lexical assessment with calibrated probabilities.
    if report.get("status")=="verified" and not conflicts and not retrieval["freshness_warnings"]:
        cautious=any(d["metadata"].get("evidence_quality")=="review" for d in sources)
        return "moderate" if cautious or retrieval["lexical_coverage"]<.35 else "high"
    if report.get("status") in {"verified","partial_verified","source_attributed","extractive_fallback","computed"}:return "moderate"
    return "low"


def append_warnings(answer,conflicts,retrieval):
    if conflicts:
        first=conflicts[0]["evidence"]
        pairs="\n".join(f'- "{CITATION.sub("",e["quote"])}" [{e["source"]}]' for e in first[:2])
        answer+="\n\nPotentially conflicting source excerpts (not a confirmed contradiction):\n"+pairs
    if retrieval["freshness_warnings"]:
        refs=" ".join(f"[{sid}]" for sid in retrieval["freshness_warnings"])
        answer+="\n\nFreshness limitation: the cited sources have an unknown, older, or future effective date. Current accuracy is not established. "+refs
    return answer


async def ground_answer(generator,query,sources,history,retrieval,response_style="balanced"):
    conflicts=local_conflicts(query,sources)
    if sources and time_sensitive(query) and all(s["metadata"].get("freshness") in {"unknown_date","older_than_threshold","future_date"} for s in sources):
        report={"status":"insufficient_evidence","claims":[],"confidence":"low","confidence_method":"ordinal evidence rubric; not statistically calibrated",
                "missing_information":["Recent, dated evidence"],"conflicts":conflicts,"retrieval":retrieval,"review_status":"freshness_gate"}
        return append_warnings("I cannot establish a current answer from these dated or undated sources. Please provide more recent evidence.",conflicts,retrieval),report
    try:draft=await generator.generate_async(query,sources,history,response_style=response_style)
    except Exception:draft=""
    report={"status":"insufficient_evidence","claims":[],"invalid_citations":[],"missing_information":[],"unverified_claims":0}
    best=None
    for attempt in range(settings.GROUNDING_MAX_REVISIONS+1):
        claims=claims_from(draft) if isinstance(draft,str) and len(draft)<=15000 else []
        if not claims or len(claims)>settings.GROUNDING_MAX_CLAIMS:break
        try:review=await generator.grounding_review(query,draft,claims,sources)
        except Exception:review=None
        if review is None:
            report["review_status"]="unavailable";break
        draft,checked=repair_reviewed_citations(draft,claims,review,sources,query)
        report.update(checked)
        supported_count=sum(c["status"]=="supported" for c in checked["claims"])
        if supported_count and (best is None or supported_count>best[0]):best=(supported_count,checked)
        if checked["conflicts"]:conflicts.extend(checked["conflicts"])
        if checked["valid"]:
            report.update(status="verified",attempts=attempt+1,review_status="model_review_and_local_quote_checks")
            if checked["missing_information"]:
                draft+="\n\nSome requested details were not established by the available evidence."
            break
        if attempt<settings.GROUNDING_MAX_REVISIONS:
            try:draft=await generator.grounding_revision(query,sources,history,draft,checked,response_style=response_style)
            except Exception:break
    if report["status"]!="verified":
        recovered=await recover_supported_answer(generator,query,sources,best[1]) if best else None
        if recovered:
            draft,checked=recovered
            report.update(checked,status="partial_verified",review_status="verified_subset")
            conflicts.extend(checked["conflicts"])
            if checked["missing_information"]:
                draft+="\n\nSome requested details were not established by the available evidence."
        else:
            identity=identity_answer(query,sources)
            if identity:
                draft=identity
                report.update(status="source_attributed",review_status="direct_source_identity",claims=[],unverified_claims=0,valid=False)
            else:
                draft,status=extractive_fallback(query,sources,retrieval["lexical_coverage"])
                report["status"]=status
                report["review_status"]=report.get("review_status","not_supported")
    report["conflicts"]=conflicts[:5]
    report["confidence"]=evidence_confidence(report,sources,retrieval,conflicts)
    report["confidence_method"]="ordinal evidence rubric; not statistically calibrated"
    report["retrieval"]=retrieval
    report["response_token_budget"]=response_budget(query,sources)
    # No unsupported draft or fabricated citations are ever streamed as the answer.
    return append_warnings(draft,conflicts,retrieval),report
