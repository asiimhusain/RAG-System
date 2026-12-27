import os
import uuid
import json
import base64
import httpx
import asyncio
import time
import re
import threading
from pathlib import Path
from datetime import date
from collections import OrderedDict
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, ValidationError
from fastapi import APIRouter, UploadFile, File, HTTPException, BackgroundTasks, Form
from fastapi.responses import StreamingResponse, Response
from typing import List, Literal
from app.config import settings
from app.core.document_processor import DocumentProcessor, profile_document
from app.core.multimodal import SUPPORTED, IMAGES, MediaError, fetch_website
from app.core.vector_store import VectorStoreManager, embedding_cache_stats
from app.core.retriever import RetrieverReranker
from app.core.generator import AnswerGenerator
from app.core.query_processor import QueryProcessor, local_plan, calculation_expression, DOCUMENT_CUE, GENERAL_CUE
from app.core.chat_history import ChatHistoryManager
from app.core.memory import build_context, preference_from, title_for, MemoryContext, recall_request, recall_answer
from app.core.grounding import prepare_evidence, ground_answer, REFUSAL, append_warnings, concepts
from app.core.agent import Agent
from app.core.architectures import choose_architecture
from app.core.document_catalog import scoped_identity
from app.core.knowledge import KnowledgeRegistry, KnowledgeError, quality_catalog, inspect_knowledge, gap_from_analysis
from app.core.knowledge_sync import validate_source, approved_databases, sync_claimed
from app.api.schemas import (
    QueryRequest, QueryResponse, StatusResponse, DocumentChunk, 
    ChatSession, ChatMessage, RenameSessionRequest
)
from app.utils.logger import get_logger
from app.core.performance import response_cache, response_key, retrieval_cache, rerank_cache, selected_model, configured_models, selected_profile
from app.core.evaluation import EvaluationStore, benchmark, benchmark_summary, observe_answer
from app.core.security import injection_signals, filter_evidence, redact, redact_value, StreamingRedactor, audit, audit_rows, provider_health, scan_file, ScanError
from app.core.job_queue import JobQueue, QueueFull, run_job
from app.core.serverless_state import KnowledgeBusy, knowledge_writer

logger = get_logger(__name__)
router = APIRouter()

CHAT_ATTACHMENT_EXTENSIONS=frozenset({".pdf",".docx",".xlsx",".csv",".txt"})|frozenset(IMAGES)
CHAT_ATTACHMENT_MAX_FILES=5
EXTRACT_TEXT_REQUEST=re.compile(r"\b(?:extract|show|print|return|give|transcribe|ocr)\b.{0,80}\b(?:all|full|complete)?\s*(?:the\s+)?(?:text|content|words?)\b|\b(?:all|full|complete)\s+(?:the\s+)?(?:text|content)\b",re.I|re.S)

# Lazy load helper functions for Core System components
_doc_processor = None
_vector_store = None
_retriever = None
_generator = None
_query_processor = None
_chat_history = None

# Global in-memory cache for synthesized audio to make repeated voice playback instant (0ms)
_TTS_AUDIO_CACHE = OrderedDict()
_MAX_TTS_CACHE = 32
_TTS_STREAM_CLIENT = None
_INIT_LOCK = threading.RLock()
_CHAT_HISTORY_LOCK = threading.Lock()
_GENERATOR_LOCK = threading.Lock()
_QUERY_PROCESSOR_LOCK = threading.Lock()
_UPLOAD_JOBS = OrderedDict()
_JOB_LOCK = threading.Lock()
_KNOWLEDGE_RESET_LOCK = threading.RLock()

def get_doc_processor():
    global _doc_processor
    with _INIT_LOCK:
        if _doc_processor is None:
            _doc_processor = DocumentProcessor()
        return _doc_processor

def get_sarvam_api_keys():
    """Return configured Sarvam keys in priority order, without duplicate attempts."""
    keys = (
        settings.SARVAM_API_KEY,
        settings.SARVAM_API_KEY_2,
        settings.SARVAM_API_KEY_3,
    )
    return list(dict.fromkeys(key.strip() for key in keys if key and key.strip()))

def get_tts_stream_client():
    global _TTS_STREAM_CLIENT
    if _TTS_STREAM_CLIENT is None or _TTS_STREAM_CLIENT.is_closed:
        _TTS_STREAM_CLIENT = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=8.0, read=25.0, write=8.0),
            limits=httpx.Limits(max_connections=40, max_keepalive_connections=20, keepalive_expiry=30.0),
        )
    return _TTS_STREAM_CLIENT

async def close_tts_stream_client():
    global _TTS_STREAM_CLIENT
    if _TTS_STREAM_CLIENT is not None:
        await _TTS_STREAM_CLIENT.aclose()
        _TTS_STREAM_CLIENT = None

def get_vector_store():
    global _vector_store
    with _INIT_LOCK:
        if _vector_store is None:
            _vector_store = VectorStoreManager()
        return _vector_store

def get_retriever():
    global _retriever
    with _INIT_LOCK:
        if _retriever is None:
            _retriever = RetrieverReranker(get_vector_store())
        return _retriever

def get_generator():
    global _generator
    with _GENERATOR_LOCK:
        if _generator is None:
            _generator = AnswerGenerator()
        return _generator

def get_query_processor():
    global _query_processor
    with _QUERY_PROCESSOR_LOCK:
        if _query_processor is None:
            _query_processor = QueryProcessor()
        return _query_processor


def experience_metadata(req, feedback_preferences=None):
    feedback_preferences=feedback_preferences or {}
    return {"research_mode":feedback_preferences.get("selected_research_mode",req.research_mode),
            "effective_research_mode":req.research_mode,
            "response_style":feedback_preferences.get("selected_response_style",req.response_style),
            "effective_response_style":req.response_style,
            "feedback_adaptation":feedback_preferences.get("feedback_adaptation",{}),
            "generation_model":req.generation_model,"document_ids":req.document_ids,
            "compare_documents":req.compare_documents,"filters":req.filters.model_dump(mode="json",exclude_none=True) if req.filters else {},
            "architecture":req.architecture,"memory_mode":req.memory_mode}

def apply_feedback_preferences(req):
    selected_research_mode=req.research_mode
    selected_response_style=req.response_style
    guidance=get_chat_history().feedback_guidance(req.session_id) if req.session_id else {}
    if req.research_mode=="auto":req.research_mode=guidance.get("research_mode","fast")
    if req.response_style=="auto":req.response_style=guidance.get("response_style","balanced")
    return {"selected_research_mode":selected_research_mode,
            "selected_response_style":selected_response_style,
            "feedback_adaptation":guidance}

def enforce_query_security(req):
    if req.generation_model and req.generation_model not in configured_models():
        raise HTTPException(422,"Select a configured model.")
    if req.document_ids:
        req.architecture="hybrid"
        req.memory_mode="off"
    if req.research_mode=="fast":
        req.top_k=min(req.top_k or 8,12)
        req.top_n=min(req.top_n or min(3,req.top_k),3,req.top_k)
        if req.architecture=="auto":req.architecture="hybrid"
    elif req.research_mode=="deep":
        if req.top_k is None:req.top_k=30
        if req.top_n is None:req.top_n=min(10,req.top_k)
        if req.architecture=="auto" and not req.document_ids:req.architecture="multi_hop"
    if req.top_k is not None and req.top_n is not None and req.top_n>req.top_k:
        raise HTTPException(422,"top_n cannot exceed top_k")
    if settings.SECURITY_PII_MASKING and redact(req.query)!=req.query:
        audit("pii_masking_applied","/api/v1/query",200)
    if settings.SECURITY_PROMPT_SCREEN and injection_signals(req.query):
        audit("prompt_injection_blocked","/api/v1/query",422)
        raise HTTPException(422,"Request contains a suspected instruction-override pattern. Rephrase the question.")


def structured_attachment_text(extracted):
    text=str(extracted)
    media_type=getattr(extracted,"media_type","text")
    if media_type=="pdf" and getattr(extracted,"page_starts",None):
        starts=list(extracted.page_starts)
        pages=[]
        for index,start in enumerate(starts):
            end=starts[index+1] if index+1<len(starts) else len(text)
            page=text[start:end].strip()
            pages.append(f"### Page {index+1}\n\n{page}" if page else f"### Page {index+1}\n\n_(No readable text on this page.)_")
        return "\n\n".join(pages)
    spans=getattr(extracted,"spans",())
    if media_type=="spreadsheet" and spans:
        sheets={}
        for start,end,metadata in spans:
            value=text[start:end].strip()
            if value:sheets.setdefault(metadata.get("sheet") or "Table",[]).append(value)
        if sheets:return "\n\n".join(f"### Sheet: {name}\n\n"+"\n".join(rows) for name,rows in sheets.items())
    if media_type=="image":
        recognized=[]
        for start,end,metadata in spans:
            if metadata.get("evidence_type")!="ocr":continue
            value=text[start:end].strip()
            value=re.sub(r"^OCR transcript:\s*","",value,count=1,flags=re.I)
            if value:recognized.append(value)
        return "\n".join(recognized)
    return text


def full_attachment_extraction(query):
    return bool(EXTRACT_TEXT_REQUEST.search(query))


def full_attachment_answer(query,attachments):
    if attachments and all(item["media_type"]=="image" for item in attachments):
        content="\n\n".join(structured_attachment_text(item["text"]) for item in attachments).strip()
        return content or "No readable text was detected in the image."
    title="## Extracted content" if full_attachment_extraction(query) else "## File content"
    sections=[title]
    for item in attachments:
        sections.append(f"### {item['name']}\n\n{structured_attachment_text(item['text'])}")
    return "\n\n".join(sections)


async def process_chat_attachments(files):
    if not files:raise MediaError("Choose at least one file to attach.")
    total_size=0;processed=[]
    try:
        if len(files)>CHAT_ATTACHMENT_MAX_FILES:raise MediaError("Attach up to five files at a time.")
        settings.UPLOAD_DIR.mkdir(parents=True,exist_ok=True)
        processor=await run_in_threadpool(get_doc_processor)
        for upload in files:
            filename=str(upload.filename or "").replace("\\","/").rsplit("/",1)[-1].strip()
            if not filename or len(filename)>255 or any(ord(char)<32 for char in filename):
                raise MediaError("One of the attached files has an invalid filename.")
            extension=Path(filename).suffix.lower()
            if extension not in CHAT_ATTACHMENT_EXTENSIONS:
                raise MediaError(f"{filename} is not supported. Attach an image, PDF, Excel, TXT or Word file.")
            path=settings.UPLOAD_DIR/("chat-"+uuid.uuid4().hex+extension)
            size=0
            try:
                with path.open("xb") as target:
                    while True:
                        chunk=await upload.read(1024*1024)
                        if not chunk:break
                        size+=len(chunk);total_size+=len(chunk)
                        if total_size>settings.MAX_UPLOAD_BYTES:
                            raise MediaError("Attached files exceed the 20 MB total limit.")
                        target.write(chunk)
                if size==0:raise MediaError(f"{filename} is empty.")
                try:await run_in_threadpool(scan_file,str(path),filename)
                except ScanError as exc:raise MediaError(f"{filename} was blocked by the file safety scan.") from exc
                try:extracted=await run_in_threadpool(processor.extract_text_content,str(path),filename)
                except MediaError:raise
                except Exception as exc:raise MediaError(f"{filename} could not be read. Check that it is a supported, unprotected file.") from exc
                try:
                    profile=await run_in_threadpool(profile_document,extracted,filename)
                    chunks=await run_in_threadpool(processor.chunk_text,extracted,filename,None,None,None,profile)
                except Exception as exc:raise MediaError(f"{filename} could not be prepared for question answering.") from exc
                media_type=getattr(extracted,"media_type","text")
                documents=[]
                for chunk in chunks:
                    metadata={**chunk.metadata,"source_file":filename,"media_type":media_type,"chat_attachment":True}
                    metadata.setdefault("evidence_type","chat_attachment")
                    documents.append({"content":chunk.page_content,"metadata":metadata,"score":None})
                processed.append({"name":filename,"media_type":media_type,"warnings":list(getattr(extracted,"warnings",[]) or []),"text":extracted,"documents":documents})
            finally:
                path.unlink(missing_ok=True)
    finally:
        await asyncio.gather(*(upload.close() for upload in files),return_exceptions=True)
    if not processed:raise MediaError("No readable files were attached.")
    return processed


def rank_attachment_documents(query,attachments,limit=8):
    documents=[doc for attachment in attachments for doc in attachment["documents"]]
    if not documents:return []
    query_terms=concepts(query)
    scored=[]
    for index,doc in enumerate(documents):
        content_terms=concepts(doc.get("content",""))
        score=len(query_terms&content_terms)/max(1,len(query_terms))
        scored.append((score,index,doc))
    if query_terms and any(score>0 for score,_,_ in scored):
        scored.sort(key=lambda item:(-item[0],item[1]))
    return [doc for _,_,doc in scored[:max(1,min(int(limit),20))]]


async def prepare_query(req, history, attached_files=None):
    if req.filters and req.filters.knowledge_base_id:
        _, clean = await run_in_threadpool(validate_knowledge_scope, req.filters.knowledge_base_id, req.filters.folder or "")
        if req.filters.folder is not None:req.filters.folder=clean
    filters = req.filters.conditions() if req.filters else ()
    attachment_mode=attached_files is not None
    preference=None if attachment_mode else preference_from(req.query)
    recall=None if attachment_mode else recall_request(req.query)
    if attachment_mode:
        plan=local_plan(req.query,getattr(history,"planner_history",history),force_documents=True)
        plan.route="documents";plan.architecture_answer=None
        architecture_trace={"requested":"attached_files","selected":"temporary_file_context","reason":"Attached files are processed for this answer only","reflection_requested":False}
        if full_attachment_extraction(req.query):
            plan.architecture_answer=full_attachment_answer(req.query,attached_files)
            docs=[]
        else:docs=rank_attachment_documents(req.query,attached_files,req.top_n or 8)
    elif req.document_ids:
        plan=local_plan(req.query,force_documents=True)
        plan.route="documents"
        plan.architecture_answer=None
    elif (preference or recall) and settings.MEMORY_ENABLED:
        plan=local_plan(req.query)
    elif req.research_mode=="fast":
        plan=local_plan(req.query,getattr(history,"planner_history",history),force_documents=bool(filters) or req.architecture not in {"auto","hybrid"})
    else:
        processor = await run_in_threadpool(get_query_processor)
        plan = await processor.plan(req.query, getattr(history,"planner_history",history), force_documents=bool(filters) or (settings.RAG_ARCHITECTURES_ENABLED and req.architecture not in {"auto","hybrid"}) or (settings.AGENT_ENABLED and req.architecture=="agentic_rag"))
    if not attachment_mode:architecture_trace=None
    memory_trace=getattr(history,"trace",None)
    if not attachment_mode and recall and settings.MEMORY_ENABLED and not req.document_ids:
        plan.route="general";plan.intent="conversation";plan.architecture_answer=recall_answer(history,recall)
        return plan,[],{**plan.public(),"memory":memory_trace or {}}
    if not attachment_mode and preference and settings.MEMORY_ENABLED and not req.document_ids:
        plan.route="general";plan.intent="conversation"
        if req.memory_mode=="off" or (memory_trace and memory_trace.get("mode")=="off"):
            plan.architecture_answer="Memory is disabled. Enable memory to save this preference."
        else:
            try:
                await run_in_threadpool(get_chat_history().save_preference,preference)
                plan.architecture_answer="Saved your preference: "+preference
            except ValueError as exc:plan.architecture_answer=str(exc)
        analysis=plan.public()
        analysis["memory"]=memory_trace or {}
        analysis["memory"]["preference_saved"]=plan.architecture_answer.startswith("Saved your preference:")
        return plan,[],analysis
    agent_trace=None
    if plan.route == "documents" and not attachment_mode:
        selected,reason=choose_architecture(req.architecture,plan,plan.standalone_query,filters)
        use_agent=settings.AGENT_ENABLED and (req.architecture=="agentic_rag" or (settings.RAG_ARCHITECTURES_ENABLED and selected=="agentic_rag"))
        if req.document_ids:
            retriever=await run_in_threadpool(get_retriever)
            n=min(req.top_n or 4, max(1,20//len(req.document_ids)))
            k=max(n,req.top_k or 15)
            docs=[]
            for doc_id in req.document_ids:
                doc_filters=(*filters,("document_id","eq",doc_id))
                if req.research_mode=="fast":
                    returned=await retriever.async_retrieve_fast(req.query,top_k=k,top_n=n,filters=doc_filters,plan=plan)
                else:
                    returned=await retriever.async_retrieve_and_rerank(req.query,top_k=k,top_n=n,filters=doc_filters,plan=plan)
                if any(d.get("metadata",{}).get("document_id")!=doc_id for d in returned):
                    raise HTTPException(403,"Retrieved evidence failed the selected document scope.")
                docs.extend(returned[:n])
            architecture_trace={"requested":"hybrid","selected":"hybrid","reason":"independent retrieval for selected document versions","reflection_requested":False}
        elif use_agent:
            direct_tool=bool(calculation_expression(req.query))
            retriever=None if direct_tool else await run_in_threadpool(get_retriever)
            generator=None if direct_tool else await run_in_threadpool(get_generator)
            docs,agent_trace,direct=await Agent(retriever,generator).run(req.query,plan,filters,req.top_k,req.top_n)
            architecture_trace={"requested":req.architecture,"selected":"agentic_rag","reason":reason,
                                "steps":[{"action":step["tool"],"status":step["status"]} for step in agent_trace["steps"]],"reflection_requested":False}
            if direct is not None:plan.architecture_answer=direct
        elif req.research_mode=="fast" and req.architecture in {"auto","hybrid"}:
            retriever=await run_in_threadpool(get_retriever)
            docs=await retriever.async_retrieve_fast(req.query,top_k=req.top_k,top_n=req.top_n,filters=filters,plan=plan)
            architecture_trace={"requested":req.architecture,"selected":"hybrid","reason":"fast single-pass retrieval","reflection_requested":False}
        elif settings.RAG_ARCHITECTURES_ENABLED:
            retriever = await run_in_threadpool(get_retriever)
            docs, architecture_trace, direct = await retriever.retrieve_architected(
                req.query, top_k=req.top_k, top_n=req.top_n, filters=filters, plan=plan, architecture=req.architecture)
            if direct is not None:plan.architecture_answer=direct
        else:
            retriever = await run_in_threadpool(get_retriever)
            docs = await retriever.async_retrieve_and_rerank(
                req.query, top_k=req.top_k, top_n=req.top_n, filters=filters, plan=plan,allow_rerank=req.research_mode!="fast")
    elif not attachment_mode:
        docs = []
    docs,blocked=filter_evidence(docs)
    if blocked:
        audit("retrieved_injection_blocked","/api/v1/query",200)
        if plan.architecture_answer is not None:plan.architecture_answer=None
    if req.document_ids and not docs:plan.architecture_answer=REFUSAL
    docs=redact_value(docs)
    analysis = plan.public()
    analysis["experience"]=experience_metadata(req)
    if attachment_mode:
        analysis["attachments"]=[{"name":item["name"],"media_type":item["media_type"],"warnings":item["warnings"]} for item in attached_files]
        analysis["attachment_extraction"]=full_attachment_extraction(req.query)
    analysis["security"]={"blocked_evidence":blocked,"pii_masking":settings.SECURITY_PII_MASKING}
    analysis["knowledge_scope"]={"knowledge_base_id":req.filters.knowledge_base_id if req.filters else None,
                                 "folder":req.filters.folder if req.filters else None}
    if memory_trace is not None:analysis["memory"]=memory_trace
    if architecture_trace is not None:analysis["architecture"]=architecture_trace
    if agent_trace is not None:analysis["agent"]=agent_trace
    explicit_document_request=bool(attachment_mode or req.document_ids or filters or (DOCUMENT_CUE.search(req.query) and not GENERAL_CUE.search(req.query)))
    if plan.route=="documents":
        docs,relevance=prepare_evidence(plan.standalone_query,docs)
        if settings.GROUNDING_ENABLED:
            status="direct_file_extraction" if analysis.get("attachment_extraction") else "skipped_fast_mode" if req.research_mode=="fast" else "pending"
            analysis["grounding"]={"status":status,"retrieval":relevance}
        if plan.architecture_answer is not None:
            if analysis.get("attachment_extraction"):
                pass
            elif settings.GROUNDING_ENABLED and docs and all(d["metadata"].get("evidence_type") in {"sql_result","calculator_result","document_catalog"} for d in docs):
                plan.architecture_answer=append_warnings(plan.architecture_answer+" "+" ".join(f"[{d['metadata']['citation_id']}]" for d in docs),[],relevance)
                analysis["grounding"].update(status="computed",confidence="moderate" if relevance["freshness_warnings"] else "high",
                    confidence_method="deterministic tool result; source accuracy is not independently established")
            elif settings.GROUNDING_ENABLED:analysis["grounding"].update(status="insufficient_evidence",confidence="low")
        elif not docs and (settings.GROUNDING_ENABLED or explicit_document_request):
            plan.architecture_answer=REFUSAL
            if settings.GROUNDING_ENABLED:
                analysis["grounding"].update(status="insufficient_evidence",confidence="low")
    if analysis.get("grounding",{}).get("confidence") and req.research_mode!="fast":
        calibration=await run_in_threadpool(get_chat_history().grounding_calibration)
        analysis["grounding"]["calibration"]=calibration["bands"].get(analysis["grounding"]["confidence"],{})
    analysis["selected_query_branches"] = sorted({
        branch for doc in docs for branch in doc.get("metadata",{}).get("query_branches",[])})
    return plan, docs, analysis


def get_chat_history():
    global _chat_history
    with _CHAT_HISTORY_LOCK:
        if _chat_history is None:
            _chat_history = ChatHistoryManager()
        return _chat_history


class GroundingFeedbackRequest(BaseModel):
    correct: bool


@router.get("/grounding/calibration")
def grounding_calibration():
    return get_chat_history().grounding_calibration()


@router.put("/grounding/feedback/{message_id}")
def grounding_feedback(message_id:int,req:GroundingFeedbackRequest):
    if not get_chat_history().set_grounding_feedback(message_id,req.correct):raise HTTPException(404,"No grounded assistant message found")
    return get_chat_history().grounding_calibration()


async def verified_answer(generator,req,plan,docs,history,analysis):
    key=response_key(req,plan,docs,history,analysis)
    cached=response_cache.get(key) if key else None
    if cached is not None:
        answer,report=cached
        analysis["performance"]={"response_cache":"hit","method":"conservative normalized intent and identical evidence"}
    else:
        answer,report=await ground_answer(generator,plan.standalone_query,docs,history,analysis["grounding"]["retrieval"],req.response_style)
        if key:
            analysis["performance"]={"response_cache":"miss"}
            if report.get("status")=="verified" and not report.get("conflicts") and not report.get("retrieval",{}).get("freshness_warnings"):
                response_cache.put(key,(answer,report))
    calibration=await run_in_threadpool(get_chat_history().grounding_calibration)
    report["calibration"]=calibration["bands"].get(report.get("confidence"),{})
    analysis["grounding"]=report
    if analysis.get("architecture",{}).get("reflection_requested"):
        analysis["architecture"]["reflection"]={"status":report["status"],"method":"claim-level grounding review"}
    return answer


async def conversation_context(db,req,session_id):
    if not settings.MEMORY_ENABLED:
        if req.memory_mode=="off":return MemoryContext(trace={"mode":"off"})
        return await run_in_threadpool(db.get_messages,session_id,4)
    return await build_context(db,session_id,req.query,req.memory_mode,allow_remote=req.research_mode!="fast")


def update_job(job_id, status, **details):
    with _JOB_LOCK:
        job={**_UPLOAD_JOBS.get(job_id,{}),**details,"status":status}
        _UPLOAD_JOBS[job_id] = job
        while len(_UPLOAD_JOBS) > 200:
            completed = next((k for k, v in _UPLOAD_JOBS.items() if v["status"] in {"indexed", "failed"}), None)
            if completed is None:
                break
            _UPLOAD_JOBS.pop(completed)
    if status in {"indexed","failed"}:
        filename=job.get("filename") or job.get("source_file") or "Document"
        record_ingestion_notification(status,filename,job.get("detail"))


def record_ingestion_notification(status,filename,detail=None):
    success=status=="indexed"
    try:
        get_chat_history().add_admin_notification(
            "indexing_success" if success else "indexing_failed",
            "Indexing complete" if success else "Indexing failed",
            f"{filename} was added to the knowledge base." if success else f"{filename}: {detail or 'Indexing failed. Please retry after checking the backend.'}"
        )
    except Exception:
        logger.exception("Could not save the Admin indexing notification")


def process_file_background(job_id, processor, extracted, filename, category, document_date, profile, base="default",folder=""):
    try:
        update_job(job_id,"indexing")
        if base=="default" and not folder:
            result=get_vector_store().ingest_document(processor,extracted,filename,category,document_date,profile)
        else:result=get_vector_store().ingest_document(processor,extracted,filename,category,document_date,profile,knowledge_base_id=base,folder=folder)
        update_job(job_id,"indexed",**result)
    except Exception:
        logger.exception("Document indexing failed")
        update_job(job_id,"failed",detail="Indexing failed. Please retry after checking the backend.")


def queued_ingestion(payload):
    filename=payload.get("filename") or "Document"
    try:
        processor=get_doc_processor()
        docdate=date.fromisoformat(payload["document_date"]) if payload["document_date"] else None
        args=(processor,payload["extracted"],filename,payload["category"],docdate,payload["profile"])
        if payload["base"]=="default" and not payload["folder"]:
            result=get_vector_store().ingest_document(*args)
        else:result=get_vector_store().ingest_document(*args,knowledge_base_id=payload["base"],folder=payload["folder"])
    except Exception:
        record_ingestion_notification("failed",filename)
        raise
    record_ingestion_notification("indexed",filename)
    return result


def submit_ingestion(background_tasks,job_id,processor,extracted,filename,category,document_date,profile,base,folder):
    with _KNOWLEDGE_RESET_LOCK:
        if settings.PERF_PERSISTENT_JOBS:
            queue=JobQueue()
            try:queue.enqueue(job_id,{"extracted":extracted,"filename":filename,"category":category,"document_date":document_date.isoformat() if document_date else None,"profile":profile,"base":base,"folder":folder})
            except QueueFull as exc:raise HTTPException(429,str(exc)) from exc
            # The worker recovers jobs after restart. This eager claim preserves
            # normal low-latency execution without waiting for its poll.
            background_tasks.add_task(run_job,queue,queued_ingestion,job_id)
        else:
            update_job(job_id,"queued",filename=filename)
            background_tasks.add_task(process_file_background,job_id,processor,extracted,filename,category,document_date,profile,base,folder)

@router.post("/upload", status_code=202)
def upload_document(background_tasks: BackgroundTasks, file: UploadFile = File(...),
                    category: str | None = Form(None, min_length=1, max_length=100),
                    document_date: date | None = Form(None),
                    knowledge_base_id: str = Form("default"), folder: str = Form("")):
    knowledge_base_id,folder=validate_knowledge_scope(knowledge_base_id,folder)
    filename = file.filename or ""
    if not filename or filename in {".", ".."} or any(c in filename for c in ("/", "\\", ":", "\x00")) or len(filename) > 255:
        raise HTTPException(400, "Invalid filename")
    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED:
        raise HTTPException(415, "Unsupported file type. Use documents, spreadsheets, presentations, images, media, HTML, source code or ZIP repositories.")
    job_id = uuid.uuid4().hex
    path = settings.UPLOAD_DIR / (job_id + ext)
    owned = False
    try:
        with path.open("xb") as buffer:
            owned = True
            size = 0
            while chunk := file.file.read(1024 * 1024):
                size += len(chunk)
                if size > settings.MAX_UPLOAD_BYTES:
                    raise HTTPException(413, "Document exceeds the upload limit")
                buffer.write(chunk)
        scan_file(path,filename)
        processor = get_doc_processor()
        extracted = processor.extract_text_content(str(path)) if ext in {".pdf",".docx",".txt"} else processor.extract_text_content(str(path),filename)
        profile = profile_document(extracted,filename,category)
        profile.update(scoped_identity(profile,knowledge_base_id,folder))
    except HTTPException:
        raise
    except (ScanError,MediaError) as exc:
        audit("upload_scan_rejected","/api/v1/upload",422)
        raise HTTPException(422,str(exc)) from exc
    except Exception as exc:
        logger.warning("Upload rejected: %s", type(exc).__name__)
        raise HTTPException(422, "Document could not be parsed or is too large") from exc
    finally:
        if owned:
            path.unlink(missing_ok=True)
        file.file.close()
    submit_ingestion(background_tasks,job_id,processor,extracted,filename,category,document_date,profile,knowledge_base_id,folder)
    return {"message":"File accepted for indexing","filename":filename,"extracted_text":extracted[:8000],
            "document_id":profile["document_id"],"job_id":job_id,"quality_status":profile["quality_status"],
            "quality_warnings":profile["quality_warnings"],"category":profile["category"],"media_type":profile["media_type"]}


class WebsiteRequest(BaseModel):
    knowledge_base_id: str = "default"
    folder: str = ""
    url: str = Field(min_length=9,max_length=2048)
    category: str | None = Field(default=None,max_length=100)
    document_date: date | None = None


@router.post("/ingest-website",status_code=202)
def ingest_website(request: WebsiteRequest,background_tasks: BackgroundTasks):
    import hashlib
    from urllib.parse import urlsplit
    base,folder=validate_knowledge_scope(request.knowledge_base_id,request.folder)
    try:
        extracted=fetch_website(request.url)
        host=urlsplit(request.url).hostname
        filename=f"{host}-{hashlib.sha256(request.url.encode()).hexdigest()[:12]}.html"
        processor=get_doc_processor()
        profile=profile_document(extracted,filename,request.category)
        profile.update(scoped_identity(profile,base,folder))
    except MediaError as exc:
        raise HTTPException(422,str(exc)) from exc
    job_id=uuid.uuid4().hex
    submit_ingestion(background_tasks,job_id,processor,extracted,filename,request.category,request.document_date,profile,base,folder)
    return {"job_id":job_id,"filename":filename,"document_id":profile["document_id"],"quality_warnings":profile["quality_warnings"],"media_type":"website"}


@router.get("/uploads/{job_id}")
def upload_status(job_id: str):
    if settings.PERF_PERSISTENT_JOBS:
        job=JobQueue().status(job_id)
        if job is None:raise HTTPException(404,"Upload job not found")
        return job
    with _JOB_LOCK:
        job = _UPLOAD_JOBS.get(job_id)
        if not job:
            raise HTTPException(404, "Upload job not found")
        return job.copy()


@router.get("/document-versions")
def document_versions():
    try:
        return {"documents":get_vector_store().list_document_versions()}
    except Exception as exc:
        missing=getattr(exc,"name",None)
        logger.warning("Document catalog unavailable (%s%s)",type(exc).__name__,f": {missing}" if missing else "")
        raise HTTPException(503,"Document catalog unavailable") from exc


def validate_knowledge_scope(base,folder=""):
    try:return KnowledgeRegistry().validate_scope(base,folder)
    except KnowledgeError as exc:raise HTTPException(422,str(exc)) from exc


def record_knowledge_gap(req,analysis,docs):
    from app.core.memory import SENSITIVE
    if req.memory_mode=="off" or SENSITIVE.search(req.query):return
    gap=gap_from_analysis(analysis,docs)
    if gap:analysis["knowledge_gap"]=gap


class KnowledgeNameRequest(BaseModel):
    name: str=Field(min_length=1,max_length=100)


class KnowledgeFolderRequest(BaseModel):
    path: str=Field(min_length=1,max_length=200)


class KnowledgeCategoryRequest(BaseModel):
    category: str=Field(min_length=1,max_length=100)


class KnowledgeSourceRequest(BaseModel):
    knowledge_base_id: str="default"
    folder: str=""
    name: str=Field(min_length=1,max_length=100)
    kind: str=Field(pattern=r"^(github|google_drive|sqlite)$")
    config: dict[str,str]
    category: str|None=Field(default=None,max_length=100)
    interval_minutes: int=Field(default=1440,ge=5,le=43200)
    enabled: bool=False


class KnowledgeScheduleRequest(BaseModel):
    interval_minutes: int=Field(default=1440,ge=5,le=43200)
    enabled: bool


@router.get("/knowledge/bases")
def knowledge_bases():
    return {"bases":KnowledgeRegistry().bases()}


@router.post("/knowledge/bases",status_code=201)
def create_knowledge_base(req:KnowledgeNameRequest):
    try:return KnowledgeRegistry().create_base(req.name)
    except KnowledgeError as exc:raise HTTPException(422,str(exc)) from exc


@router.put("/knowledge/bases/{base_id}")
def rename_knowledge_base(base_id:str,req:KnowledgeNameRequest):
    try:return KnowledgeRegistry().rename_base(base_id,req.name)
    except KnowledgeError as exc:raise HTTPException(422,str(exc)) from exc


@router.post("/knowledge/bases/{base_id}/folders",status_code=201)
def create_knowledge_folder(base_id:str,req:KnowledgeFolderRequest):
    try:return KnowledgeRegistry().create_folder(base_id,req.path)
    except KnowledgeError as exc:raise HTTPException(422,str(exc)) from exc


def knowledge_filters(base_id,folder):
    if folder is not None and base_id is None:raise HTTPException(422,"Select a knowledge base for folder filtering.")
    if base_id is None:return ()
    base,clean=validate_knowledge_scope(base_id,folder or "")
    return (("knowledge_base_id","eq",base),)+((("folder","eq",clean),) if folder is not None else ())


class ClearKnowledgeRequest(BaseModel):
    confirmation: str = Field(max_length=5)


def clear_knowledge_index(req:ClearKnowledgeRequest):
    try:
        with knowledge_writer():
            return clear_index_under_lock(req)
    except KnowledgeBusy as exc:
        raise HTTPException(409,str(exc)) from exc


def clear_index_under_lock(req):
    if req.confirmation!="CLEAR":
        raise HTTPException(400,"Type CLEAR to confirm deletion of indexed documents.")
    with _KNOWLEDGE_RESET_LOCK:
        if settings.PERF_PERSISTENT_JOBS:
            stats=JobQueue().stats()
            busy=stats.get("queued",0)+stats.get("indexing",0)
        else:
            with _JOB_LOCK:
                busy=any(job.get("status") in {"queued","indexing"} for job in _UPLOAD_JOBS.values())
        if busy:raise HTTPException(409,"Wait for active uploads to finish before clearing.")
        try:
            store=get_vector_store()
            paused=KnowledgeRegistry().pause_sources_for_reset()
            deleted=store.clear_index()
            audit("knowledge_index_cleared","/admin/api/clear",200)
            return {"deleted_chunks":deleted,"paused_sources":paused}
        except HTTPException:raise
        except (KnowledgeError,ValueError) as exc:raise HTTPException(409,str(exc)) from exc
        except Exception as exc:
            logger.error("Knowledge index reset failed: %s",type(exc).__name__)
            raise HTTPException(503,"Could not confirm the entire index was cleared. Check the document count before retrying.") from exc


@router.get("/knowledge/catalog")
def knowledge_catalog(base_id:str|None=None,folder:str|None=None):
    filters=knowledge_filters(base_id,folder)
    if folder is not None:folder=filters[-1][2]
    return quality_catalog(get_vector_store().list_document_versions(),base_id,folder)


@router.get("/knowledge/graph")
def knowledge_graph(base_id:str|None=None,folder:str|None=None):
    filters=knowledge_filters(base_id,folder)
    records=get_vector_store().architecture_snapshot().eligible(filters)
    return inspect_knowledge(records)


@router.get("/knowledge/gaps")
def knowledge_gaps(base_id:str|None=None):
    if base_id is not None:validate_knowledge_scope(base_id)
    return {"gaps":get_chat_history().knowledge_gaps(base_id)}


def manage_knowledge_document(key,category=None,delete=False):
    try:
        with knowledge_writer():
            return manage_document_under_lock(key,category,delete)
    except KnowledgeBusy as exc:
        raise HTTPException(409,str(exc)) from exc


def manage_document_under_lock(key,category,delete):
    import re
    if not re.fullmatch(r"(?:legacy-)?[a-f0-9]{64}",key):raise HTTPException(400,"Invalid catalog document ID.")
    store=get_vector_store()
    row=next((v for v in store.list_document_versions() if v.get("catalog_id")==key),None)
    if not row:raise HTTPException(404,"Document not found.")
    if delete and row.get("sync_source_id") and KnowledgeRegistry().source(row["sync_source_id"]):
        raise HTTPException(409,"Remove the synchronization source first to prevent automatic re-indexing.")
    try:
        result=store.manage_document(key,category=category,delete=delete)
        if not result:raise HTTPException(404,"Document not found.")
        return result
    except ValueError as exc:raise HTTPException(422,str(exc)) from exc


@router.put("/knowledge/documents/{key}")
def update_knowledge_document(key:str,req:KnowledgeCategoryRequest):
    category=req.category.strip()
    if not category:raise HTTPException(422,"Category cannot be blank.")
    return manage_knowledge_document(key,category=category)


@router.delete("/knowledge/documents/{key}")
def delete_knowledge_document(key:str):
    return manage_knowledge_document(key,delete=True)


@router.get("/knowledge/sources")
def knowledge_sources():
    return {"sources":KnowledgeRegistry().sources(),"scheduler_enabled":settings.KNOWLEDGE_SYNC_ENABLED,
            "sqlite_sources":sorted(approved_databases()),"github_token_configured":bool(settings.KNOWLEDGE_GITHUB_TOKEN),
            "drive_configured":bool(settings.KNOWLEDGE_GOOGLE_DRIVE_TOKEN or (settings.KNOWLEDGE_GOOGLE_CLIENT_ID and settings.KNOWLEDGE_GOOGLE_CLIENT_SECRET and settings.KNOWLEDGE_GOOGLE_REFRESH_TOKEN))}


@router.post("/knowledge/sources",status_code=201)
def create_knowledge_source(req:KnowledgeSourceRequest):
    with _KNOWLEDGE_RESET_LOCK:
        try:
            cfg=validate_source(req.kind,req.config)
            return KnowledgeRegistry().add_source(req.knowledge_base_id,req.folder,req.name,req.kind,cfg,req.category,req.interval_minutes,req.enabled)
        except KnowledgeError as exc:raise HTTPException(422,str(exc)) from exc


@router.put("/knowledge/sources/{source_id}")
def update_knowledge_source(source_id:str,req:KnowledgeScheduleRequest):
    with _KNOWLEDGE_RESET_LOCK:
        try:return KnowledgeRegistry().set_schedule(source_id,req.enabled,req.interval_minutes)
        except KnowledgeError as exc:raise HTTPException(422,str(exc)) from exc


@router.post("/knowledge/sources/{source_id}/sync",status_code=202)
def sync_knowledge_source(source_id:str,background_tasks:BackgroundTasks):
    with _KNOWLEDGE_RESET_LOCK:
        registry=KnowledgeRegistry()
        if not registry.source(source_id):raise HTTPException(404,"Source not found.")
        if settings.APP_SERVERLESS:
            if not registry.request_sync(source_id):
                raise HTTPException(409,"Source synchronization is already queued or running.")
            background_tasks.add_task(run_manual_sync,registry,source_id)
        else:
            row=registry.claim(source_id)
            if not row:raise HTTPException(409,"Source synchronization is already running.")
            background_tasks.add_task(sync_claimed,registry,row,get_vector_store)
        return {"id":source_id,"status":"running"}


def run_manual_sync(registry,source_id):
    try:
        with knowledge_writer():
            row = registry.claim(source_id, include_scheduled=False)
            if row is not None:
                sync_claimed(registry,row,get_vector_store)
    except KnowledgeBusy:
        # The scheduler will pick up the queued request.
        return


@router.delete("/knowledge/sources/{source_id}")
def delete_knowledge_source(source_id:str):
    try:KnowledgeRegistry().delete_source(source_id);return {"deleted":True}
    except KnowledgeError as exc:raise HTTPException(409,str(exc)) from exc


class TTSRequest(BaseModel):
    text: str = Field(min_length=1, max_length=2500)
    voice_id: str | None = Field(default=None, max_length=100, pattern=r"^[a-zA-Z0-9_-]+$")
    speaker: str | None = Field(default=None, max_length=100, pattern=r"^[a-zA-Z0-9_-]+$")

@router.post("/tts/stream")
async def text_to_speech_stream(req: TTSRequest):
    """Proxy Sarvam's audio stream so voice playback can begin before synthesis finishes."""
    text = redact(req.text.strip())
    if not text:
        raise HTTPException(status_code=400, detail="Text cannot be empty")

    sarvam_keys = get_sarvam_api_keys()
    if not sarvam_keys:
        raise HTTPException(status_code=503, detail="Streaming speech is not configured")

    speaker = req.speaker or req.voice_id or settings.SARVAM_VOICE or "simran_enhi_customer"
    payload = {
        "text": text,
        "language_code": settings.SARVAM_LANGUAGE_CODE or "en-IN",
        "speaker": speaker,
        "model": settings.SARVAM_MODEL or "bulbul:v4-flash",
        "output_audio_codec": "mp3",
        "pace": 1.0,
        "enable_preprocessing": True,
    }
    client = get_tts_stream_client()
    upstream = None
    audio_iterator = None
    first_chunk = None
    for slot, sarvam_key in enumerate(sarvam_keys, start=1):
        key_deadline = time.monotonic() + 8
        try:
            request = client.build_request(
                "POST",
                "https://api.sarvam.ai/text-to-speech/stream",
                json=payload,
                headers={"api-subscription-key": sarvam_key, "Accept": "audio/mpeg"},
            )
            upstream = await asyncio.wait_for(
                client.send(request, stream=True),
                timeout=max(0.01, key_deadline - time.monotonic()),
            )
        except Exception as exc:
            logger.warning("Sarvam streaming TTS key slot %s unavailable (%s)", slot, type(exc).__name__)
            upstream = None
            continue

        if upstream.status_code != 200:
            logger.warning("Sarvam streaming TTS key slot %s returned status %s", slot, upstream.status_code)
            await upstream.aclose()
            upstream = None
            continue

        audio_iterator = upstream.aiter_raw()
        try:
            first_chunk = b""
            while not first_chunk:
                remaining = key_deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Timed out waiting for the first audio chunk")
                first_chunk = await asyncio.wait_for(anext(audio_iterator), timeout=remaining)
        except StopAsyncIteration:
            logger.warning("Sarvam streaming TTS key slot %s returned an empty audio body", slot)
        except Exception as exc:
            logger.warning("Sarvam streaming TTS key slot %s produced no audio (%s)", slot, type(exc).__name__)
        else:
            break

        await upstream.aclose()
        upstream = None
        audio_iterator = None
        first_chunk = None

    if upstream is None or audio_iterator is None or first_chunk is None:
        raise HTTPException(status_code=503, detail="Streaming speech is temporarily unavailable")

    async def audio_chunks():
        try:
            yield first_chunk
            async for chunk in audio_iterator:
                if chunk:
                    yield chunk
        except httpx.HTTPError as exc:
            logger.warning("Sarvam audio stream ended (%s)", type(exc).__name__)
            raise
        finally:
            await upstream.aclose()

    return StreamingResponse(
        audio_chunks(),
        media_type="audio/mpeg",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.post("/tts")
async def text_to_speech(req: TTSRequest):
    """Convert text to speech, preferring Sarvam Bulbul before configured fallbacks."""
    text = redact(req.text.strip())
    if not text:
        raise HTTPException(status_code=400, detail="Text cannot be empty")
    
    cache_key = (
        text,
        req.voice_id,
        req.speaker,
        settings.SARVAM_MODEL,
        settings.SARVAM_VOICE,
        settings.SARVAM_LANGUAGE_CODE,
        settings.ELEVENLABS_VOICE_ID,
    )
    if cache_key in _TTS_AUDIO_CACHE:
        audio, mime = _TTS_AUDIO_CACHE[cache_key]
        _TTS_AUDIO_CACHE.move_to_end(cache_key)
        return Response(audio, media_type=mime)

    def audio_response(audio, mime):
        if len(audio) <= 2 * 1024 * 1024:
            _TTS_AUDIO_CACHE[cache_key] = (audio, mime)
            _TTS_AUDIO_CACHE.move_to_end(cache_key)
            while len(_TTS_AUDIO_CACHE) > _MAX_TTS_CACHE:
                _TTS_AUDIO_CACHE.popitem(last=False)
        return Response(audio, media_type=mime)
    
    # 1. Prefer Sarvam Bulbul TTS (Indian voice).
    speaker = req.speaker or req.voice_id or settings.SARVAM_VOICE or "simran_enhi_customer"
    payload = {
        "text": text,
        "language_code": settings.SARVAM_LANGUAGE_CODE or "en-IN",
        "speaker": speaker,
        "model": settings.SARVAM_MODEL or "bulbul:v4-flash",
        "output_audio_codec": "mp3",
        "pace": 1.0,
        "enable_preprocessing": True,
    }
    for slot, sarvam_key in enumerate(get_sarvam_api_keys(), start=1):
        try:
            headers = {
                "api-subscription-key": sarvam_key,
                "Content-Type": "application/json"
            }
            async with httpx.AsyncClient(timeout=8) as client:
                resp = await client.post("https://api.sarvam.ai/text-to-speech", json=payload, headers=headers)
            if resp.status_code == 200:
                audios = resp.json().get("audios", [])
                if audios:
                    audio_data = base64.b64decode(audios[0])
                    if audio_data:
                        return audio_response(audio_data, "audio/mpeg")
                logger.warning("Sarvam TTS key slot %s returned no audio; trying the next key", slot)
                continue
            logger.warning("Sarvam TTS key slot %s returned status %s; trying the next key", slot, resp.status_code)
        except Exception as exc:
            logger.warning("Sarvam TTS key slot %s unavailable (%s); trying the next key", slot, type(exc).__name__)

    # 2. Attempt ElevenLabs TTS API
    voice_id = req.voice_id or settings.ELEVENLABS_VOICE_ID or "21m00Tcm4TlvDq8ikWAM"
    api_key = settings.ELEVENLABS_API_KEY
    elevenlabs_skip = not api_key or api_key.startswith("sk_zxbohrz2_")
    if not elevenlabs_skip:
        try:
            url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
            headers = {
                "xi-api-key": api_key,
                "Content-Type": "application/json"
            }
            payload = {
                "text": text,
                "model_id": "eleven_monolingual_v1",
                "voice_settings": {
                    "stability": 0.5,
                    "similarity_boost": 0.75
                }
            }
            async with httpx.AsyncClient(timeout=8) as client:
                resp = await client.post(url, json=payload, headers=headers)
            if resp.status_code == 200:
                audio_data = resp.content
                return audio_response(audio_data, "audio/mpeg")
            else:
                logger.warning("ElevenLabs status %s; falling back", resp.status_code)
        except Exception as e:
            logger.error(f"Error calling ElevenLabs API: {e}. Falling back to Edge TTS.")
    
    # 3. Fallback to Edge-TTS (Free Indian-accented female neural voice)
    try:
        import edge_tts
        communicate = edge_tts.Communicate(text, voice="en-IN-NeerjaNeural")
        audio_bytes = bytearray()
        async with asyncio.timeout(10):
            async for chunk in communicate.stream():
                if chunk["type"] == "audio":
                    audio_bytes.extend(chunk["data"])
        if audio_bytes:
            audio_data = bytes(audio_bytes)
            return audio_response(audio_data, "audio/mpeg")
    except Exception as e:
        logger.warning("Edge TTS unavailable (%s)",type(e).__name__)
    
    raise HTTPException(status_code=500, detail="Failed to synthesize speech audio")

def generation_failure(exc):
    if isinstance(exc, KnowledgeBusy):
        return 503, "The knowledge index is being updated. Please retry shortly."
    """Return actionable, sanitized errors without exposing provider bodies or keys."""
    if isinstance(exc, ImportError) and "socksio" in str(exc).lower():
        return 503, "Python SOCKS proxy support is missing. Install the project requirements in the Python environment running the server, then restart it."
    if isinstance(exc, ImportError):
        return 503, "A required Python dependency is unavailable. Install the project requirements and restart the server."
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status == 401:
            return 503, "The AI provider rejected authentication. Check the configured API key."
        if status == 402:
            return 503, "The AI provider requires account credits. Check the provider balance."
        if status == 403:
            return 503, "The AI provider or network denied the request. Check provider access and proxy configuration."
        if status == 429:
            return 503, "The AI provider is rate limited. Wait briefly and try again."
        if status in (400, 404):
            return 503, "The AI provider rejected the request or model. Check the configured provider and model."
        if status >= 500:
            return 503, "The AI provider is temporarily unavailable. Please retry."
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return 504, "The AI provider timed out. Please retry or check the network connection."
    if isinstance(exc, (httpx.NetworkError, httpx.ProxyError)):
        return 503, "Could not connect to the AI provider. Check network and proxy access."
    return 500, "Generation failed. Please retry."


@router.post("/query", response_model=QueryResponse)
async def query_system(req: QueryRequest):
    """Executes the full RAG pipeline: retrieval -> reranking -> LLM generation with history."""
    logger.info("Query received")
    request_started_at = time.perf_counter()
    feedback_preferences = await run_in_threadpool(apply_feedback_preferences, req)
    enforce_query_security(req)
    
    # Check or generate session_id
    session_title=None
    session_id = req.session_id
    chat_history = await run_in_threadpool(get_chat_history)
    if session_id and not await run_in_threadpool(chat_history.session_exists, session_id):
        raise HTTPException(404, "Session not found")
    if not session_id:
        session_id = str(uuid.uuid4())
        # First message query sets the session title
        title = title_for(req.query) if settings.MEMORY_ENABLED else req.query[:40] + ("..." if len(req.query) > 40 else "")
        session_title=title
        await run_in_threadpool(chat_history.create_session, session_id, title)
        
    # Get previous conversation messages for context
    history = await conversation_context(chat_history,req,session_id)
    
    model_token=selected_model.set(req.generation_model)
    profile_token=selected_profile.set((req.research_mode,req.compare_documents))
    try:
        plan, top_docs, analysis = await prepare_query(req, history)
        analysis["experience"]=experience_metadata(req,feedback_preferences)
        answer = plan.direct_answer()
        if answer is None:
            generator = await run_in_threadpool(get_generator)
            if plan.route == "general":
                answer = await generator.generate_async(req.query, [], history, mode="general", response_style=req.response_style)
            elif settings.GROUNDING_ENABLED and "grounding" in analysis and req.research_mode!="fast":
                answer=await verified_answer(generator,req,plan,top_docs,history,analysis)
            elif settings.RAG_REFLECTION_ENABLED and analysis.get("architecture",{}).get("reflection_requested"):
                answer,reflection=await generator.generate_reflective(req.query,top_docs,history,response_style=req.response_style)
                analysis["architecture"]["reflection"]=reflection
            else:
                answer = await generator.generate_async(req.query, top_docs, history,response_style=req.response_style)

        answer=redact(answer)
        analysis["response_time_ms"] = max(0, round((time.perf_counter() - request_started_at) * 1000))
        analysis=redact_value(analysis)
        sources = [DocumentChunk(**doc) for doc in top_docs]
        
        record_knowledge_gap(req,analysis,top_docs)
        observe_answer(req.query,answer,top_docs,analysis)
        # Save user message and assistant answer to SQLite
        _,message_id=await run_in_threadpool(chat_history.add_turn, session_id, req.query, answer, top_docs, analysis,req.memory_mode)
        
        return QueryResponse(
            query=req.query,
            answer=answer,
            sources=sources,
            session_id=session_id,
            query_analysis=analysis, message_id=message_id
        )
    except HTTPException:
        raise
    except Exception as e:
        status, detail = generation_failure(e)
        logger.error("Query generation failed: %s (HTTP %s)", type(e).__name__, status)
        raise HTTPException(status_code=status, detail=detail) from e
    finally:
        selected_model.reset(model_token);selected_profile.reset(profile_token)

@router.post("/query/stream")
async def query_system_stream(req: QueryRequest):
    return await _query_system_stream_response(req)


@router.post("/query/stream/attachments")
async def query_system_stream_attachments(options:str=Form(...),files:List[UploadFile]=File(...)):
    try:payload=json.loads(options)
    except (TypeError,ValueError) as exc:raise HTTPException(422,"Invalid attachment query options.") from exc
    if not isinstance(payload,dict):raise HTTPException(422,"Invalid attachment query options.")
    try:req=QueryRequest.model_validate(payload)
    except ValidationError as exc:raise HTTPException(422,"Invalid query options.") from exc
    req.progress=True
    return await _query_system_stream_response(req,files)


async def _query_system_stream_response(req:QueryRequest,uploaded_files=None):
    """Streams the RAG pipeline response using Server-Sent Events (SSE)."""
    logger.info("Stream query received")
    request_started_at = time.perf_counter()
    feedback_preferences = await run_in_threadpool(apply_feedback_preferences, req)
    enforce_query_security(req)
    
    session_title=None
    session_id = req.session_id
    chat_history = await run_in_threadpool(get_chat_history)
    if session_id and not await run_in_threadpool(chat_history.session_exists, session_id):
        raise HTTPException(404, "Session not found")
    if not session_id:
        session_id = str(uuid.uuid4())
        title = title_for(req.query) if settings.MEMORY_ENABLED else req.query[:40] + ("..." if len(req.query) > 40 else "")
        session_title=title
        await run_in_threadpool(chat_history.create_session, session_id, title)
        
    history = await conversation_context(chat_history,req,session_id)
    context_ready_at = time.perf_counter()
    
    prepared=None
    if not req.progress and uploaded_files is None:
        token=selected_model.set(req.generation_model)
        profile=selected_profile.set((req.research_mode,req.compare_documents))
        try:
            prepared=await prepare_query(req,history)
        except HTTPException:
            raise
        except Exception as e:
            status, detail = generation_failure(e)
            logger.error("Stream retrieval failed: %s (HTTP %s)", type(e).__name__, status)
            raise HTTPException(status_code=status, detail=detail) from e
        finally:selected_model.reset(token);selected_profile.reset(profile)

    async def event_generator():
        model_token=selected_model.set(req.generation_model)
        profile_token=selected_profile.set((req.research_mode,req.compare_documents))
        processed_attachments=None
        try:
            if uploaded_files is not None:
                yield "data: "+json.dumps({"type":"progress","stage":"attachments","message":"Reading attached files","session_id":session_id,"session_title":session_title})+"\n\n"
                processed_attachments=await process_chat_attachments(uploaded_files)
            if req.progress:
                retrieval_message=("Finding relevant content in your files" if processed_attachments is not None else "Searching your documents") if req.research_mode=="fast" else ("Finding relevant file content" if processed_attachments is not None else "Planning query and retrieving evidence")
                yield "data: "+json.dumps({"type":"progress","stage":"retrieval","message":retrieval_message,"session_id":session_id,"session_title":session_title})+"\n\n"
                plan,top_docs,analysis=await prepare_query(req,history,processed_attachments)
                yield "data: "+json.dumps({"type":"progress","stage":"generation","message":"Writing your answer" if req.research_mode=="fast" else "Evidence ready; generating and checking the answer","sources":len(top_docs)})+"\n\n"
            else:plan,top_docs,analysis=prepared
            retrieval_ready_at = time.perf_counter()

            def log_first_token():
                now = time.perf_counter()
                logger.info(
                    "Query first token mode=%s context_ms=%.0f retrieval_ms=%.0f generation_ms=%.0f total_ms=%.0f",
                    req.research_mode,
                    (context_ready_at - request_started_at) * 1000,
                    (retrieval_ready_at - context_ready_at) * 1000,
                    (now - retrieval_ready_at) * 1000,
                    (now - request_started_at) * 1000,
                )
            analysis["experience"]=experience_metadata(req,feedback_preferences)
            if processed_attachments is not None:
                analysis["experience"]["attachments"]=[{"name":item["name"],"media_type":item["media_type"],"warnings":item["warnings"]} for item in processed_attachments]
            sources=[DocumentChunk(**doc) for doc in top_docs]
            sources_dict=list(top_docs)
            direct = plan.direct_answer()
            if (processed_attachments and full_attachment_extraction(req.query)
                    and all(item["media_type"]=="image" for item in processed_attachments)):
                # Keep image text extraction deterministic: do not let a model
                # add descriptions or interpretations to an OCR-only request.
                direct = full_attachment_answer(req.query,processed_attachments)
            if direct is None and settings.GROUNDING_ENABLED and "grounding" in analysis and req.research_mode!="fast":
                generator=await run_in_threadpool(get_generator)
                direct=await verified_answer(generator,req,plan,top_docs,history,analysis)
            elif direct is None and settings.RAG_REFLECTION_ENABLED and analysis.get("architecture",{}).get("reflection_requested"):
                generator=await run_in_threadpool(get_generator)
                direct,reflection=await generator.generate_reflective(req.query,top_docs,history,response_style=req.response_style)
                analysis["architecture"]["reflection"]=reflection
            direct=redact(direct) if direct is not None else None
            analysis.update(redact_value(analysis))
            if not analysis.get("attachment_extraction"):record_knowledge_gap(req,analysis,top_docs)
            yield f"data: {json.dumps({'type': 'metadata', 'session_id': session_id, 'session_title':session_title, 'sources': [s.model_dump() for s in sources], 'query_analysis': analysis})}\n\n"

            if direct is not None:
                full_answer = direct
                for offset in range(0,len(direct),4000):
                    if offset == 0:
                        log_first_token()
                    yield f"data: {json.dumps({'type': 'token', 'content': direct[offset:offset+4000]})}\n\n"
            else:
                full_answer = ""
                generator = await run_in_threadpool(get_generator)
                redactor=StreamingRedactor() if settings.SECURITY_PII_MASKING else None
                tokens = (generator.generate_stream(req.query, [], history, mode="general", voice_mode=req.voice_mode,response_style=req.response_style)
                          if plan.route == "general" else generator.generate_stream(req.query, top_docs, history, voice_mode=req.voice_mode,response_style=req.response_style))
                async for chunk in tokens:
                    safe_chunk=redactor.feed(chunk) if redactor else chunk
                    if safe_chunk:
                        if not full_answer:
                            log_first_token()
                        full_answer+=safe_chunk
                        yield f"data: {json.dumps({'type': 'token', 'content': safe_chunk})}\n\n"
                if redactor:
                    safe_chunk=redactor.finish()
                    if safe_chunk:
                        if not full_answer:
                            log_first_token()
                        full_answer+=safe_chunk
                        yield f"data: {json.dumps({'type':'token','content':safe_chunk})}\n\n"

            analysis["response_time_ms"] = max(0, round((time.perf_counter() - request_started_at) * 1000))
            if not analysis.get("attachment_extraction"):observe_answer(req.query,full_answer,sources_dict,analysis)
            memory_mode="off" if processed_attachments is not None else req.memory_mode
            user_message_id,message_id=await run_in_threadpool(chat_history.add_turn, session_id, req.query, full_answer, sources_dict, analysis,memory_mode)
            yield f"data: {json.dumps({'type':'saved','message_id':message_id,'user_message_id':user_message_id,'evaluation':analysis.get('evaluation'),'response_time_ms':analysis['response_time_ms']})}\n\n"
            
            yield "data: [DONE]\n\n"
        except MediaError as e:
            yield f"data: {json.dumps({'type': 'error', 'content': str(e)})}\n\n"
        except Exception as e:
            status, detail = generation_failure(e)
            logger.error("Stream generation failed: %s (HTTP %s)", type(e).__name__, status)
            yield f"data: {json.dumps({'type': 'error', 'content': detail})}\n\n"
        finally:
            selected_model.reset(model_token);selected_profile.reset(profile_token)

    return StreamingResponse(event_generator(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/performance")
def performance_status():
    snapshot=getattr(_vector_store,"_hybrid_snapshot",None)
    return {"caches":{"retrieval":retrieval_cache.stats(),"rerank":rerank_cache.stats(),"response":response_cache.stats(),"embedding":embedding_cache_stats()},
            "latency_24h":EvaluationStore().summary(hours=24) if settings.EVAL_ENABLED else None,
            "query_stack_warm":bool(_retriever and snapshot),
            "durable_jobs":JobQueue().stats() if settings.PERF_PERSISTENT_JOBS else {},
            "local_embeddings":bool(settings.PERF_LOCAL_EMBEDDING_PATH),
            "economy_model_configured":bool(settings.PERF_ECONOMY_MODEL),"fallback_models_configured":bool(settings.PERF_FALLBACK_MODELS),
            "cache_enabled":settings.PERF_CACHE_ENABLED,"response_cache_enabled":settings.PERF_RESPONSE_CACHE}


@router.get("/status", response_model=StatusResponse)
def system_status():
    """Returns vector store document chunk count."""
    try:
        store = get_vector_store()
        return StatusResponse(status="running", document_count=store.count(), vector_store=store.active_store, embedding_model=getattr(getattr(store,"embeddings",None),"model",settings.EMBEDDING_MODEL) if isinstance(getattr(getattr(store,"embeddings",None),"model",None),str) else settings.EMBEDDING_MODEL)
    except Exception as exc:
        missing=getattr(exc,"name",None)
        logger.error("Vector store unavailable (%s%s)",type(exc).__name__,f": {missing}" if missing else "")
        raise HTTPException(503, "Vector store unavailable") from exc

@router.get("/sessions", response_model=List[ChatSession])
def get_sessions():
    """Fetches all chat sessions."""
    sessions = get_chat_history().get_sessions()
    return [
        ChatSession(
            id=s["id"],
            title=s["title"],
            created_at=str(s["created_at"])
        ) for s in sessions
    ]

@router.get("/sessions/{session_id}/messages", response_model=List[ChatMessage])
def get_session_messages(session_id: str):
    """Fetches all messages for a specific session."""
    if not get_chat_history().session_exists(session_id):
        raise HTTPException(404, "Session not found")
    messages = get_chat_history().get_messages(session_id)
    formatted = []
    for m in messages:
        sources = []
        if m.get("sources"):
            for s in m["sources"]:
                # Ensure structure matches DocumentChunk
                sources.append(DocumentChunk(
                    content=s.get("content", ""),
                    metadata=s.get("metadata", {}),
                    score=s.get("score")
                ))
        formatted.append(ChatMessage(
            id=m["id"],
            role=m["role"],
            content=m["content"],
            sources=sources,
            created_at=str(m["created_at"]),query_analysis=m.get("query_analysis"),
            helpful=m.get("helpful"),feedback_reason=m.get("feedback_reason")
        ))
    return formatted

@router.delete("/sessions/{session_id}")
def delete_session(session_id: str):
    """Deletes a chat session."""
    if not get_chat_history().delete_session(session_id):
        raise HTTPException(404, "Session not found")
    return {"message": f"Session {session_id} deleted successfully."}

@router.put("/sessions/{session_id}")
def rename_session(session_id: str, req: RenameSessionRequest):
    """Renames a chat session."""
    if not get_chat_history().rename_session(session_id, req.title):
        raise HTTPException(404, "Session not found")
    return {"message": f"Session renamed to {req.title}."}



@router.get("/experience/options")
def experience_options():
    return {"models":configured_models(),"default_model":settings.GENERATION_MODEL,
            "modes":["auto","fast","balanced","deep"],
            "response_styles":["auto","balanced","concise","detailed","bullets","simple"]}

class BranchRequest(BaseModel):
    message_id:int=Field(gt=0)

@router.post("/sessions/{session_id}/branch",status_code=201)
def branch_chat(session_id:str,req:BranchRequest):
    branch=get_chat_history().branch_before(session_id,req.message_id,str(uuid.uuid4()))
    if branch is None:raise HTTPException(404,"Saved user message not found")
    return branch

class ResponseFeedbackRequest(BaseModel):
    helpful:bool
    reason:Literal["incorrect","wrong_sources","off_topic","missing_details","too_verbose","hard_to_understand","other"]|None=None

@router.put("/experience/feedback/{message_id}")
def response_feedback(message_id:int,req:ResponseFeedbackRequest):
    if not get_chat_history().set_response_feedback(message_id,req.helpful,req.reason):raise HTTPException(404,"Saved assistant message not found")
    return {"helpful":req.helpful,"reason":None if req.helpful else req.reason}

@router.get("/experience/preview/{document_id}")
def document_preview(document_id:str,offset:int=0,focus:str|None=None):
    import re
    if not re.fullmatch(r"[a-f0-9]{64}",document_id) or not 0<=offset<=100000 or (focus is not None and len(focus)>256):raise HTTPException(422,"Invalid document preview request")
    records=get_vector_store().architecture_snapshot().eligible((("document_id","eq",document_id),))
    records=[r for r in records if r.doc.metadata.get("document_id")==document_id]
    if not records:raise HTTPException(404,"Indexed document not found")
    records=sorted(records,key=lambda r:(r.doc.metadata.get("page_start") or 0,r.doc.metadata.get("chunk_index") or 0,r.id))
    if focus is not None and offset==0:
        index=next((i for i,r in enumerate(records) if r.id==focus),0)
        offset=max(0,index-2)
    docs=[{"content":r.doc.page_content[:16000],"metadata":{**{k:v for k,v in r.doc.metadata.items() if k!="table_row_json"},"chunk_id":r.id}} for r in records[offset:offset+10]]
    docs,_=filter_evidence(docs)
    return {"chunks":redact_value(docs),"total":len(records),"offset":offset,"next_offset":offset+10 if offset+10<len(records) else None}

@router.get("/experience/export/{message_id}/{fmt}")
def export_response(message_id:int,fmt:str):
    from app.core.exports import export_answer
    if fmt not in {"csv","pdf","docx"}:raise HTTPException(422,"Invalid export format")
    row=get_chat_history().evaluation_message(message_id)
    if row is None:raise HTTPException(404,"Saved answer not found")
    try:data,media=export_answer(redact_value(row),fmt)
    except ValueError as exc:raise HTTPException(422,str(exc))
    return Response(content=data,media_type=media,headers={"Content-Disposition":f'attachment; filename="rag-answer-{message_id}.{fmt}"'})
