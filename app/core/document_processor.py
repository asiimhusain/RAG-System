"""Structure-aware document ingestion with bounded local and optional vector semantics."""
from pathlib import Path
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass
import hashlib
import json
import math
import re
import unicodedata
from typing import List

from langchain_core.documents import Document
from langchain_text_splitters import RecursiveCharacterTextSplitter
from app.config import settings
from app.core.hybrid_retrieval import terms, expand_query
from app.core.query_processor import extract_entities, detect_language


SCHEMA = "smart-v3"


class ExtractedText(str):
    def __new__(cls, text, page_starts=(), headings=(), spans=(), warnings=(), media_type="text", source_hash=""):
        obj = super().__new__(cls, text)
        obj.page_starts = tuple(page_starts)
        obj.headings = tuple(headings)
        obj.spans=tuple(spans)
        obj.warnings=tuple(warnings)
        obj.media_type=media_type
        obj.source_hash=source_hash
        return obj


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def document_identity(text, filename):
    # Retain Phase 1's document ID for exact same extracted content.
    normalized = unicodedata.normalize("NFC", str(text).replace("\r\n","\n").replace("\r","\n"))
    normalized = "\n".join(line.rstrip() for line in normalized.split("\n")).strip()
    provenance=getattr(text,"source_hash","")
    spans=getattr(text,"spans",())
    source_suffix=("\0"+provenance+"\0"+json.dumps(spans,sort_keys=True,ensure_ascii=False)) if spans or provenance else ""
    return {"document_id":digest(filename+"\0"+str(text)+source_suffix), "content_hash":digest(normalized+source_suffix),
            "document_family":digest(unicodedata.normalize("NFC",filename).casefold())}


def token_count(text):
    """Conservative local subword estimate; a separate UTF-8 byte ceiling is enforced."""
    count = 0
    for word in re.findall(r"\w+|[^\w\s]|[^\S\n]+|\n", text, re.UNICODE):
        if word.isspace():
            count += max(1,math.ceil(len(word)/8)) if "\n" in word else max(0, math.ceil(len(word)/8)-1)
        elif word.isascii() and word.isalnum():
            count += max(1,math.ceil(len(word)/4))
        else:
            count += max(1,math.ceil(len(word.encode("utf-8"))/3))
    return count


def safe_tokens(text):
    return len(text.encode("utf-8"))


def heading_level(line, previous_blank=False):
    text=line.strip()
    if not text or len(text)>100 or len(text.split())>14:
        return None
    markdown=re.match(r"^(#{1,6})\s+(.+)$",text)
    if markdown:
        return len(markdown[1]),markdown[2].strip()
    numbered=re.match(r"^(\d+(?:\.\d+)*)(?:[.)])?\s+([A-Za-z][^.!?]{1,85})$",text)
    if numbered and ('.' in numbered[1] or previous_blank) and not numbered[2].endswith((".",",",";")):
        return min(6,len(numbered[1].split("."))),text
    letters=[c for c in text if c.isalpha()]
    if len(letters)>=4 and all(c.isupper() for c in letters):
        return 1,text
    words=text.split()
    if previous_blank and 2<=len(words)<=8 and not text.endswith((".","?","!",":",",",";")):
        if all(w[:1].isupper() or w.lower() in {"of","and","the","in","for","to","a"} for w in words):
            return 2,text
    return None


CATEGORIES = {
    "policy":{"policy","eligibility","refund","compliance","guidelines","leave","procedure"},
    "technical":{"api","architecture","software","database","code","deployment","algorithm","server","system"},
    "finance":{"invoice","revenue","balance","payment","expense","tax","financial","budget","amount"},
    "legal":{"agreement","contract","party","liability","jurisdiction","clause","terms","law"},
    "resume":{"resume","experience","education","skills","internship","certifications","curriculum"},
    "research":{"abstract","methodology","experiment","hypothesis","references","research","results","dataset"},
    "manual":{"installation","manual","troubleshooting","instructions","maintenance","user guide","setup"},
    "report":{"report","findings","recommendations","analysis","conclusion","assessment","performance"},
    "education":{"lesson","course","syllabus","chapter","learning","assignment","exam","curriculum"},
    "meeting":{"meeting","agenda","minutes","attendees","action items","discussion","decisions"},
}


def classify(text,filename,override=None):
    if override and override.strip():
        return override.strip(), "user"
    sample=(Path(filename).stem+" "+text[:30000]).casefold()
    vocabulary=set(terms(sample))
    scored=sorted(((sum((word in vocabulary) if " " not in word else (word in sample) for word in words),name)
                   for name,words in CATEGORIES.items()),reverse=True)
    if scored[0][0]>=2:
        return scored[0][1],"automatic"
    return Path(filename).suffix.lstrip(".").lower() or "document","file_type"


def sentences(text):
    # Keep decimal points, identifiers, and punctuation inside source spans.
    return [m.group().strip() for m in re.finditer(r"[^\n]+?(?:[.!?]+(?=\s|$)|(?=\n|$))",text) if m.group().strip()]


def quality_report(text):
    raw=str(text); compact=[c for c in raw if not c.isspace()]
    warnings=list(getattr(text,"warnings",())); score=max(0,100-10*len(warnings))
    if len(compact)<80:
        warnings.append("Very little extracted text");score-=20
    if compact:
        bad=sum(c=="\ufffd" or (not c.isprintable()) for c in compact)
        if bad/len(compact)>.02:
            warnings.append("Unreadable or replacement characters detected");score-=30
        if sum(c.isalnum() for c in compact)/len(compact)<.4:
            warnings.append("Low readable text density");score-=25
    pages=getattr(text,"page_starts",())
    if pages:
        empty=sum(not raw[start:end].strip() for start,end in zip(pages,[*pages[1:],len(raw)]))
        if empty:
            warnings.append(f"{empty} PDF page(s) have no extracted text; OCR may be needed");score-=min(35,10+5*empty)
    lines=[line.strip() for line in raw.splitlines() if len(line.strip())>15]
    if len(lines)>=8 and len(set(lines))/len(lines)<.5:
        warnings.append("Repeated lines or boilerplate detected");score-=15
    score=max(0,score)
    return {"quality_score":score,"quality_status":"good" if score>=85 else "needs_review" if score>=50 else "poor",
            "quality_warnings":warnings,"character_count":len(raw),"page_count":len(pages)}


def profile_document(text,filename,category=None):
    vocabulary=Counter(terms(str(text)[:120000]))
    # Prefer substantive tokens rather than isolated letters or digits.
    keywords=[w for w,_ in vocabulary.most_common(60) if len(w)>2 and not w.isdecimal()][:12]
    entities=extract_entities(str(text)[:30000])
    detected,category_source=classify(text,filename,category)
    # Extractive summary: cover the beginning and choose informative source sentences.
    source_sentences=sentences(str(text)[:120000])
    candidates=[s for s in source_sentences if len(s)>=12]
    ranking=sorted(range(len(candidates)),key=lambda i:(-sum(vocabulary.get(w,0) for w in set(terms(candidates[i])))/max(1,len(terms(candidates[i]))),i))
    picked=[]
    total=0
    for i in dict.fromkeys(([0] if candidates else [])+ranking[:12]):
        s=candidates[i]
        if len(s)<=550-total and len(picked)<4:
            picked.append((i,s));total+=len(s)+1
    summary=" ".join(s for _,s in sorted(picked)) or str(text).strip()[:550]
    return {**document_identity(text,filename),**quality_report(text),
            "category":detected,"category_source":category_source,"summary":summary[:550],
            "keywords":keywords,"entities":entities,"language":detect_language(str(text)[:5000]),
            "title":Path(filename).stem,"media_type":getattr(text,"media_type","text")}


@dataclass
class Section:
    start:int
    end:int
    heading:str
    level:int
    page:int


def sections(text):
    raw=str(text); pages=getattr(text,"page_starts",())
    explicit={offset:(level,title) for offset,level,title in getattr(text,"headings",())}
    detected={}; previous_blank=True
    for match in re.finditer(r"[^\n]*(?:\n|$)",raw):
        line=match.group().rstrip("\r\n")
        if not line.strip():
            previous_blank=True
            continue
        h=explicit.get(match.start()) or heading_level(line,previous_blank)
        if h:
            detected[match.start()]=h
        previous_blank=False
    detected.update(explicit)
    boundaries=sorted({0,len(raw),*pages,*detected,*(i for a,b,_ in getattr(text,"spans",()) for i in (a,b))})
    stack=[]; result=[]
    for start,end in zip(boundaries,boundaries[1:]):
        if start in detected:
            level,title=detected[start]
            stack=[(l,t) for l,t in stack if l<level]
            stack.append((level,title))
        if not raw[start:end].strip():
            continue
        page=bisect_right(pages,start) if pages else 0
        result.append(Section(start,end," > ".join(t for _,t in stack),stack[-1][0] if stack else 0,page))
    return result


def bounded_units(text, start, end, max_tokens, max_bytes):
    """Produce source offsets for sentence/line units, splitting oversize units safely."""
    units=[]
    for match in re.finditer(r"[^\n]+?(?:[.!?]+(?=\s|$)|(?=\n|$))",text[start:end]):
        a,b=start+match.start(),start+match.end()
        while a<b and text[a].isspace():a+=1
        while b>a and text[b-1].isspace():b-=1
        while a<b:
            if b-a<=max_bytes and token_count(text[a:b])<=max_tokens and safe_tokens(text[a:b])<=max_bytes:
                units.append((a,b));break
            lo,hi=a+1,min(b,a+max_bytes)
            while lo<hi:
                mid=(lo+hi+1)//2
                if token_count(text[a:mid])<=max_tokens and safe_tokens(text[a:mid])<=max_bytes:
                    lo=mid
                else:hi=mid-1
            cut=lo
            whitespace=max(text.rfind(" ",a,cut),text.rfind("\t",a,cut))
            if whitespace>a and whitespace-a>=(cut-a)//2:cut=whitespace
            units.append((a,cut));a=cut
            while a<b and text[a].isspace():a+=1
    return units


def similarity(a,b):
    left,right=Counter(terms(expand_query(a))),Counter(terms(expand_query(b)))
    norm=math.sqrt(sum(v*v for v in left.values())*sum(v*v for v in right.values()))
    return sum(left[k]*right.get(k,0) for k in left)/norm if norm else 0.0


def vector_similarity(a,b):
    import numpy as np
    a,b=np.asarray(a,dtype=float),np.asarray(b,dtype=float)
    denom=np.linalg.norm(a)*np.linalg.norm(b)
    return float(np.dot(a,b)/denom) if denom else 0.0


class DocumentProcessor:
    def __init__(self):
        # Used only to verify historical behavior; new ingestion uses dynamic chunks.
        self.text_splitter=RecursiveCharacterTextSplitter(chunk_size=settings.CHUNK_SIZE,chunk_overlap=settings.CHUNK_OVERLAP,
            separators=["\n\n","\n"," ",""],add_start_index=True)

    def extract_text_content(self,file_path:str,filename=None)->str:
        ext=Path(file_path).suffix.lower()
        page_starts=[];headings=[];parts=[];length=0
        spans=[];warnings=[];media_type="text"
        def append(text,heading=None,sep="\n"):
            nonlocal length
            if heading:headings.append((length,*heading))
            parts.append(text);length+=len(text)+len(sep)
            if length>settings.MAX_DOCUMENT_CHARS+len(sep):
                raise ValueError("Extracted document is too large")
        if ext==".pdf":
            from pypdf import PdfReader
            with open(file_path,"rb") as handle:
                for page in PdfReader(handle).pages:
                    page_starts.append(length)
                    append(page.extract_text() or "",sep="\n\n")
            text="\n\n".join(parts)
            from app.core.multimodal import Blocks,pdf_extras
            extras=Blocks("pdf")
            pdf_extras(file_path,extras,range(1,len(page_starts)+1))
            # Keep page boundaries exact, including OCR/table blocks on their original pages.
            if extras.parts:
                original=list(parts);parts=[];page_starts=[];length=0
                extras_by_page={}
                for item,(_,_,meta) in zip(extras.parts,extras.spans):
                    extras_by_page.setdefault(meta["page"],[]).append((item,meta))
                for i,original_text in enumerate(original,1):
                    page_starts.append(length)
                    if original_text.strip():
                        a=length;append(original_text,sep="\n\n")
                        spans.append((a,a+len(original_text),{"modality":"pdf","evidence_type":"pdf_text"}))
                    else:append("",sep="\n\n")
                    for item,meta in extras_by_page.get(i,[]):
                        a=length;append(item,sep="\n\n");spans.append((a,a+len(item),meta))
                text="\n\n".join(parts)
            warnings=extras.warnings;media_type="pdf"
        elif ext==".docx":
            from docx import Document as OpenDocx
            from docx.table import Table
            from docx.text.paragraph import Paragraph
            from docx.oxml.ns import qn
            from app.core.multimodal import archive, Blocks, visual
            with archive(file_path):pass  # enforce archive bounds before parsing
            doc=OpenDocx(file_path)
            for child in doc.element.body.iterchildren():
                if child.tag==qn("w:p"):
                    par=Paragraph(child,doc)
                    style=par.style.name if par.style else ""
                    heading=None
                    if style=="Title":heading=(1,par.text.strip())
                    elif re.match(r"Heading \d+",style):heading=(int(style.split()[-1]),par.text.strip())
                    append(par.text,heading if heading and heading[1] else None)
                elif child.tag==qn("w:tbl"):
                    table=Table(child,doc)
                    for row in table.rows:
                        append(" | ".join(cell.text for cell in row.cells))
            # Embedded document images are actual visual evidence, not guessed from filenames.
            extras=Blocks("document")
            for part in doc.part.related_parts.values():
                if part.content_type.startswith("image/"):
                    visual(extras,part.blob,asset=str(part.partname))
            for item,(_,_,meta) in zip(extras.parts,extras.spans):
                a=length;append(item);spans.append((a,a+len(item),meta))
            warnings=extras.warnings
            text="\n".join(parts)
        elif ext==".txt":
            with open(file_path,encoding="utf-8-sig") as handle:
                text=handle.read(settings.MAX_DOCUMENT_CHARS+1)
        else:
            from app.core.multimodal import extract
            return extract(file_path,filename)
        if not text.strip():
            from app.core.multimodal import MediaError
            raise MediaError("No readable text found. "+" ".join(warnings or ["Enable OCR or a vision model for scanned documents."]))
        if len(text)>settings.MAX_DOCUMENT_CHARS:
            raise ValueError("Extracted document is too large")
        return ExtractedText(text,page_starts,headings,spans,warnings,media_type)

    def chunk_text(self,text:str,filename:str,category=None,document_date=None,semantic_embedder=None,profile=None)->List[Document]:
        profile=profile or profile_document(text,filename,category)
        raw=str(text); groups=sections(text)
        max_tokens=settings.DOCUMENT_CHUNK_MAX_TOKENS
        max_bytes=settings.DOCUMENT_CHUNK_MAX_BYTES
        all_units=[bounded_units(raw,s.start,s.end,max_tokens,max_bytes) for s in groups]
        flat=[span for units in all_units for span in units]
        vectors={}
        if semantic_embedder and 2<=len(flat)<=settings.DOCUMENT_SEMANTIC_MAX_UNITS:
            try:
                values=semantic_embedder([raw[a:b] for a,b in flat])
                if len(values)==len(flat) and len({len(v) for v in values})==1 and all(len(v) for v in values):
                    vectors=dict(zip(flat,values))
                    if any(not math.isfinite(vector_similarity(v,v)) or vector_similarity(v,v)<.99 for v in values):vectors={}
            except Exception:
                # Local text cohesion is a real fallback, and no speculative text is indexed.
                vectors={}
        category=profile["category"]
        base={k:v for k,v in profile.items() if isinstance(v,(int,float,str,bool))}
        for field in ("keywords","entities","quality_warnings"):
            base[field]=json.dumps(profile[field],ensure_ascii=False)
        base.update(source_file=filename,chunking_schema=SCHEMA,semantic_method="embedding_cosine" if vectors else "lexical_cohesion",
                    token_budget_kind="estimated_subwords")
        if document_date is not None:base["document_date"]=int(document_date.strftime("%Y%m%d"))
        result=[]
        source_spans=getattr(text,"spans",())
        span_starts=[a for a,_,_ in source_spans]
        for section_no,(section,units) in enumerate(zip(groups,all_units)):
            if not units:continue
            sample=raw[section.start:section.end]
            is_structured=bool(re.search(r"(?m)^\s*(?:[-*•]\s|\d+\.\s)|\|",sample[:2500]))
            target=min(max_tokens, max(24,int(settings.DOCUMENT_CHUNK_TARGET_TOKENS*(.65 if is_structured else 1.15 if not section.heading else 1))))
            minimum=min(target,max(16,target//2))
            chunks=[];current=[]
            for span in units:
                proposed=[*current,span]
                proposed_text=raw[proposed[0][0]:proposed[-1][1]]
                if current:
                    prev=raw[current[-1][0]:current[-1][1]]
                    nxt=raw[span[0]:span[1]]
                    semantic=vector_similarity(vectors[current[-1]],vectors[span]) if vectors else similarity(prev,nxt)
                    current_size=token_count(raw[current[0][0]:current[-1][1]])
                    threshold=settings.DOCUMENT_SEMANTIC_THRESHOLD if vectors else .09
                    cut=(token_count(proposed_text)>max_tokens or safe_tokens(proposed_text)>max_bytes or
                         (current_size>=minimum and semantic<threshold) or current_size>=target)
                    if cut:
                        chunks.append((current[0][0],current[-1][1]));current=[]
                current.append(span)
            if current:chunks.append((current[0][0],current[-1][1]))
            parent_no=0;parent_tokens=0;parent_count=0
            # A short verbatim section lead enriches the retrieval input, not source evidence.
            lead=raw[units[0][0]:units[0][1]][:180]
            context=" | ".join(part for part in (profile["title"],section.heading,lead) if part)[:400]
            for a,b in chunks:
                content=raw[a:b];count=token_count(content)
                if parent_count>=4 or (parent_count and parent_tokens+count>settings.DOCUMENT_PARENT_TARGET_TOKENS):
                    parent_no+=1;parent_tokens=parent_count=0
                meta={**base,"start_index":a,"end_index":b,"chunk_index":len(result),"section_index":section_no,
                      "heading_path":section.heading,"heading_level":section.level,"section_type":"structured" if is_structured else "prose",
                      "parent_id":f'{profile["document_id"]}:{section_no}:{parent_no}',
                      "token_count_estimate":count,"utf8_bytes":safe_tokens(content),"retrieval_context":context}
                if section.page:
                    meta.update(page=section.page,page_start=section.page,page_end=section.page,evidence_type="pdf_text")
                position=bisect_right(span_starts,a)-1
                if position>=0:
                    start,end,locator=source_spans[position]
                    if start<=a and b<=end:
                        meta.update(locator)
                result.append(Document(page_content=content,metadata=meta))
                parent_tokens+=count;parent_count+=1
        for doc in result:doc.metadata["chunk_total"]=len(result)
        return result

    def process_file(self,file_path:str)->List[Document]:
        return self.chunk_text(self.extract_text_content(file_path),Path(file_path).name)


def embedding_input(doc):
    context=doc.metadata.get("retrieval_context","")
    return f"Context: {context}\nPassage: {doc.page_content}" if context else doc.page_content
