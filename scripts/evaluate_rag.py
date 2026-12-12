"""Run an opt-in offline RAG benchmark against the local indexed knowledge base.

The default mode evaluates retrieval only. Pass --generate to also call the
configured answer model and (outside fast mode) the existing grounding review.
No chat sessions or messages are written by this script.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

from app.api.routes import get_generator, prepare_query, verified_answer
from app.api.schemas import QueryRequest
from app.core.agent import external_request
from app.config import settings
from app.core.evaluation import benchmark, benchmark_summary
from app.core.performance import selected_model, selected_profile
from app.core.security import redact, redact_value


def load_cases(path: Path, limit: int):
    cases = []
    with path.open("r", encoding="utf-8-sig") as handle:
        for line_number, raw in enumerate(handle, 1):
            if not raw.strip():
                continue
            try:
                row = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Line {line_number}: invalid JSON ({exc.msg}).") from exc
            if not isinstance(row, dict):
                raise ValueError(f"Line {line_number}: each JSONL row must be an object.")
            query = row.get("query")
            expected = row.get("expected_ids")
            if not isinstance(query, str) or not query.strip():
                raise ValueError(f"Line {line_number}: query is required.")
            if not isinstance(expected, list) or not expected or any(not isinstance(v, str) or not v for v in expected):
                raise ValueError(f"Line {line_number}: expected_ids must be a non-empty list of IDs.")
            id_kind = row.get("id_kind", "document")
            if id_kind not in {"document", "chunk"}:
                raise ValueError(f"Line {line_number}: id_kind must be 'document' or 'chunk'.")
            if "filters" in row and not isinstance(row["filters"], dict):
                raise ValueError(f"Line {line_number}: filters must be an object.")
            row["id"] = str(row.get("id") or line_number)
            row["id_kind"] = id_kind
            row["query"] = query.strip()
            row["expected_ids"] = list(dict.fromkeys(expected))
            cases.append(row)
            if len(cases) >= limit:
                break
    if not cases:
        raise ValueError("No benchmark cases found.")
    return cases


def request_for(case, generate_answers):
    mode = case.get("research_mode", "fast") if generate_answers else "fast"
    architecture = case.get("architecture", "auto")
    if not generate_answers and architecture not in {"auto", "hybrid"}:
        raise ValueError("retrieval-only mode supports only 'auto' or 'hybrid' architecture.")
    return QueryRequest(
        query=case["query"],
        architecture=architecture,
        memory_mode="off",
        research_mode=mode,
        generation_model=case.get("generation_model"),
        document_ids=case.get("document_ids", []),
        compare_documents=case.get("compare_documents", False),
        external_tools=False,
        filters=case.get("filters"),
        top_k=case.get("top_k"),
        top_n=case.get("top_n"),
    )


async def evaluate_case(case, generate_answers):
    req = request_for(case, generate_answers)
    if req.external_tools or external_request(req.query):
        raise ValueError("External tools are disabled in the offline RAG benchmark.")
    model_token = selected_model.set(req.generation_model)
    profile_token = selected_profile.set((req.research_mode, req.compare_documents))
    started = time.perf_counter()
    try:
        plan, docs, analysis = await prepare_query(req, [])
        answer = ""
        if generate_answers:
            answer = plan.direct_answer()
            if answer is None:
                generator = get_generator()
                if plan.route == "general":
                    answer = await generator.generate_async(req.query, [], [], mode="general")
                elif settings.GROUNDING_ENABLED and "grounding" in analysis and req.research_mode != "fast":
                    answer, _ = await verified_answer(generator, req, plan, docs, [], analysis)
                elif settings.RAG_REFLECTION_ENABLED and analysis.get("architecture", {}).get("reflection_requested"):
                    answer, _ = await generator.generate_reflective(req.query, docs, [])
                else:
                    answer = await generator.generate_async(req.query, docs, [])
            answer = redact(answer)

        k = case.get("k", req.top_n or len(docs) or 1)
        if isinstance(k, bool) or not isinstance(k, int) or k < 1:
            raise ValueError("k must be a positive integer.")
        result = benchmark(
            req.query,
            answer,
            docs,
            analysis,
            case["expected_ids"],
            case["id_kind"],
            k,
            case.get("reference_answer") if generate_answers else None,
            case.get("ratings"),
        )
        if not generate_answers:
            for key in ("faithfulness", "answer_relevancy", "citation_accuracy",
                        "citation_reference_accuracy", "reference_answer_f1"):
                result["metrics"][key] = None
                result["methods"][key] = "not evaluated (retrieval-only mode)"
        id_field = "chunk_id" if case["id_kind"] == "chunk" else "document_id"
        retrieved = list(dict.fromkeys(
            doc.get("metadata", {}).get(id_field) for doc in docs
            if doc.get("metadata", {}).get(id_field)
        ))
        return {
            "id": case["id"],
            "status": "success",
            "route": plan.route,
            "architecture": analysis.get("architecture", {}).get("selected"),
            "grounding_status": analysis.get("grounding", {}).get("status"),
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
            "retrieved_ids": retrieved,
            **result,
        }
    finally:
        selected_model.reset(model_token)
        selected_profile.reset(profile_token)


async def run(cases, generate_answers):
    results = []
    for case in cases:
        try:
            results.append(await evaluate_case(case, generate_answers))
        except Exception as exc:
            # Keep provider response bodies and prompt contents out of the report.
            results.append({"id": case["id"], "status": "error", "error": type(exc).__name__})
    completed = [row for row in results if row["status"] == "success"]
    return {
        "mode": "answer_and_grounding" if generate_answers else "retrieval_only",
        "cases": len(results),
        "successful": len(completed),
        "failed": len(results) - len(completed),
        "summary": benchmark_summary(completed),
        "results": results,
    }


def main():
    parser = argparse.ArgumentParser(description="Evaluate RAG retrieval and optional answer grounding without touching the UI.")
    parser.add_argument("--input", required=True, type=Path, help="JSONL file with queries and expected document/chunk IDs.")
    parser.add_argument("--generate", action="store_true", help="Also generate answers; may use provider credits and take longer.")
    parser.add_argument("--limit", type=int, default=100, help="Maximum number of cases to process (1-500).")
    args = parser.parse_args()
    if not 1 <= args.limit <= 500:
        parser.error("--limit must be between 1 and 500")
    try:
        cases = load_cases(args.input, args.limit)
        report = asyncio.run(run(cases, args.generate))
    except Exception as exc:
        print(f"Evaluation could not start: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
