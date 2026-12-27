"""Local hybrid retrieval primitives layered over the Pinecone vector index."""
from __future__ import annotations
from collections import Counter, defaultdict
from dataclasses import dataclass, field
import math
import re
import unicodedata

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import numpy as np
from langchain_core.documents import Document
from app.core.document_catalog import visible_ids, metadata_matches

STOP = set("a an and are as at be by can could did do does for from had has have how i in is it of on or should that the their this to was were what when where which who why will with would you your me".split())
SYNONYMS = {
    "rag": "retrieval augmented generation", "llm": "large language model",
    "api": "application programming interface", "db": "database",
    "ml": "machine learning", "ai": "artificial intelligence",
    "ocr": "optical character recognition", "sql": "structured query language",
    "hr": "human resources", "faq": "frequently asked questions",
    "cost": "price expense fee", "price": "cost fee", "refund": "reimbursement repayment",
    "leave": "vacation absence holiday", "salary": "pay compensation wages",
    "buy": "purchase acquire", "error": "failure exception fault",
    "fix": "repair resolve remedy", "login": "authentication sign in",
    "deadline": "due date expiry", "requirements": "criteria prerequisites specifications",
    "benefits": "advantages perks", "compare": "comparison differences versus",
    "install": "setup configuration", "delete": "remove erase",
    "performance": "speed latency throughput", "security": "protection authorization",
}


def terms(text):
    # Combining marks are part of Indic, Arabic and other words, not separators.
    normalized = unicodedata.normalize("NFKC", text).casefold()
    words, run = [], []
    for char in normalized:
        if unicodedata.category(char)[0] in {"L","M","N"}:
            run.append(char)
        elif run:
            words.append("".join(run))
            run = []
    if run:
        words.append("".join(run))
    results = []
    for word in words:
        if re.search(r"[\u3040-\u30ff\u3400-\u9fff]", word):
            # Character bigrams support lexical matches without an external CJK segmenter.
            results.extend(word)
            results.extend(word[i:i+2] for i in range(len(word)-1))
        elif word not in STOP:
            results.append(word)
    return results


def expand_query(query):
    words = terms(query)
    additions = []
    for word in words:
        if word in SYNONYMS:
            additions.extend(terms(SYNONYMS[word]))
        if len(word) > 4 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
            additions.append(word[:-1])
    normalized = " ".join(words)
    for acronym, meaning in SYNONYMS.items():
        if acronym in {"rag", "llm", "api", "db", "ml", "ai", "ocr", "sql", "hr", "faq"} and f" {meaning} " in f" {normalized} ":
            additions.append(acronym)
    extra = list(dict.fromkeys(w for w in additions if w not in words))[:16]
    return query + " " + " ".join(extra) if extra else query


def complex_query(query):
    return bool(re.search(r"\b(compare|versus|vs|difference|contrast|why|explain|summari[sz]e|relationship|analy[sz]e|between|across|all|both|multiple)\b", query, re.I)
                or re.search(r"\b[A-Z]{2,}\b|\d", query) or query.count("?") > 1
                or len(terms(query)) >= 8)


def retrieval_limits(query, top_k, top_n, base_k, base_n):
    rich = complex_query(query)
    k = top_k if top_k is not None else min(50, max(base_k, top_n or base_n, base_k * 2 if rich else base_k))
    n = top_n if top_n is not None else min(k, 20, base_n + (2 if rich else 0))
    return k, n


def unit(vector):
    import numpy as np

    array = np.asarray(vector, dtype=np.float32)
    norm = np.linalg.norm(array)
    return array / norm if norm else array


@dataclass
class Record:
    id: str
    doc: Document
    vector: np.ndarray
    tokens: Counter = field(init=False)

    def __post_init__(self):
        self.vector = unit(self.vector)
        self.tokens = Counter(terms(self.doc.page_content + " " + self.doc.metadata.get("retrieval_context", "")))


@dataclass
class Candidate:
    record: Record
    score: float
    channels: tuple = ()
    context: str = ""
    context_ids: tuple = ()
    query_branches: tuple = ()


class HybridIndex:
    """Read-only snapshot of the active collection. Never stores new embeddings."""
    def __init__(self, records):
        self.records = {r.id: r for r in records}
        self.lookup = {(r.doc.page_content, str(sorted(r.doc.metadata.items()))): r.id for r in records}
        rows=[(r.id,r.doc.metadata) for r in records]
        self.current_ids=visible_ids(rows)
        self.historical_ids=visible_ids(rows,historical=True)
        self.postings = defaultdict(dict)
        self.lengths = {}
        for r in records:
            self.lengths[r.id] = sum(r.tokens.values())
            for term, count in r.tokens.items():
                self.postings[term][r.id] = count

    @classmethod
    def from_store(cls, store):
        count = store.count()
        records = []
        if hasattr(store, "snapshot_batches"):
            batches = store.snapshot_batches()
        else:
            batches = (store.get(limit=256, offset=offset, include=["documents", "metadatas", "embeddings"])
                       for offset in range(0, count, 256))
        for batch in batches:
            for i, record_id in enumerate(batch["ids"]):
                records.append(Record(record_id, Document(id=record_id, page_content=batch["documents"][i], metadata=batch["metadatas"][i] or {}), batch["embeddings"][i]))
        if count != len(records) or count != store.count():
            raise RuntimeError("Pinecone index changed during retrieval snapshot")
        return cls(records)

    def eligible(self, filters):
        eligible_ids=self.historical_ids if any(key in {"document_id","document_version"} for key,_,_ in filters) else self.current_ids
        return [r for r in self.records.values() if r.id in eligible_ids and metadata_matches(r.doc.metadata,filters)]

    def bm25(self, query, records, k):
        query_terms = set(terms(query))
        if not records or not query_terms:
            return []
        allowed = {r.id for r in records}
        avg = sum(self.lengths[rid] for rid in allowed) / len(allowed) or 1
        scores = defaultdict(float)
        for term in query_terms:
            posting = self.postings.get(term, {})
            matching = allowed.intersection(posting)
            df = len(matching)
            idf = math.log(1 + (len(allowed) - df + .5) / (df + .5))
            for rid in matching:
                frequency = posting[rid]
                scores[rid] += idf * frequency * 2.5 / (frequency + 1.5 * (.25 + .75 * self.lengths[rid] / avg))
        return sorted(scores, key=lambda rid: (-scores[rid], rid))[:k]

    @staticmethod
    def pooled(query_vector, records, k, group_key):
        import numpy as np

        groups = defaultdict(list)
        for record in records:
            key = group_key(record)
            if key is not None:
                groups[key].append(record)
        ranked = []
        for group in groups.values():
            if len(group) < 2:
                continue
            # Multiple dense representations: each passage, its parent and the document centroid.
            centroid = unit(np.mean([r.vector for r in group], axis=0))
            relevance = float(np.dot(query_vector, centroid))
            best = max(group, key=lambda r: float(np.dot(query_vector, r.vector)))
            ranked.append((relevance, best.id))
        return [rid for _, rid in sorted(ranked, key=lambda x: (-x[0], x[1]))[:k]]

    def search(self, query, vector, dense, k, filters=()):
        import numpy as np

        eligible = self.eligible(filters)
        allowed = {r.id for r in eligible}
        dense_ids = []
        for doc, _ in dense:
            rid = doc.id or self.lookup.get((doc.page_content, str(sorted(doc.metadata.items()))))
            if rid in allowed and rid not in dense_ids:
                dense_ids.append(rid)
        vector = unit(vector)
        # The ANN may have returned old or incomplete versions. Refill from
        # the same immutable eligible snapshot rather than broadening scope.
        if len(dense_ids)<min(k,len(eligible)):
            remaining=[r for r in eligible if r.id not in dense_ids]
            remaining.sort(key=lambda r:(-float(np.dot(vector,r.vector)),r.id))
            dense_ids.extend(r.id for r in remaining[:k-len(dense_ids)])
        expanded = expand_query(query)
        channels = {
            "dense": dense_ids,
            "bm25": self.bm25(query, eligible, k),
            "document_vector": self.pooled(vector, eligible, k, lambda r: r.doc.metadata.get("document_id") or r.doc.metadata.get("source_file")),
            "parent_vector": self.pooled(vector, eligible, k, lambda r: r.doc.metadata.get("parent_id")),
        }
        if expanded != query:
            channels["expanded_bm25"] = self.bm25(expanded, eligible, k)
        scores = defaultdict(float)
        contributions = defaultdict(list)
        # Weighted reciprocal rank fusion, with original dense and lexical channels dominant.
        weights = {"dense": 1.0, "bm25": 1.0, "expanded_bm25": .55, "document_vector": .55, "parent_vector": .55}
        for channel, ids in channels.items():
            for rank, rid in enumerate(ids, 1):
                scores[rid] += weights[channel] / (60 + rank)
                contributions[rid].append(channel)
        total = sum(weights[c] for c, ids in channels.items() if ids) / 61 or 1
        ranked = sorted(scores, key=lambda rid: (-scores[rid], rid))[:k]
        parents = defaultdict(list)
        for r in eligible:
            if r.doc.metadata.get("parent_id"):
                parents[r.doc.metadata["parent_id"]].append(r)
        result = []
        for rid in ranked:
            r = self.records[rid]
            siblings = parents.get(r.doc.metadata.get("parent_id"), [])
            # A legacy chunk has no verified position or parent; do not invent one.
            siblings = sorted(siblings, key=lambda x: x.doc.metadata.get("chunk_index", 0))
            context = merge_chunks(siblings) if siblings else r.doc.page_content
            result.append(Candidate(r, scores[rid] / total, tuple(contributions[rid]), context,
                                    tuple(x.id for x in siblings) or (rid,)))
        return result


def merge_chunks(records):
    text = ""
    previous_end = None
    for record in records:
        part = record.doc.page_content
        offset = record.doc.metadata.get("start_index", -1)
        overlap = previous_end - offset if previous_end is not None and offset >= 0 else 0
        if 0 < overlap <= min(len(text), len(part)) and text[-overlap:] == part[:overlap]:
            text += part[overlap:]
        else:
            text += ("\n" if text else "") + part
        previous_end = offset + len(part) if offset >= 0 else None
    return text


def mmr(candidates, n, diversity=.25):
    import numpy as np

    remaining = list(candidates)
    chosen = []
    while remaining and len(chosen) < n:
        def objective(c):
            similarity = max((max(0.0, float(np.dot(c.record.vector, s.record.vector))) for s in chosen), default=0)
            if any(c.context_ids == s.context_ids for s in chosen):
                similarity = 1.0
            covered = {branch for selected in chosen for branch in selected.query_branches if branch.startswith("subquestion:")}
            novel = any(branch.startswith("subquestion:") and branch not in covered for branch in c.query_branches)
            return (1 - diversity) * c.score - diversity * similarity + (.08 if novel else 0)
        distinct = [c for c in remaining if not any(c.context_ids == s.context_ids for s in chosen)]
        if not distinct:
            break
        best = max(distinct, key=objective)
        remaining = [c for c in remaining if c is not best]
        chosen.append(best)
    return chosen


def compress(query, text, limit=1800, anchor=""):
    """Select verbatim sentences/lines around the matched passage, within a budget."""
    if len(text) <= limit:
        return text
    # Periods inside IDs and decimal numbers do not split a sentence.
    spans = [(m.start(), m.end(), m.group().strip()) for m in re.finditer(
        r"[^\n]+?(?:[.!?]+(?=\s|$)|(?=\n|$))", text) if m.group().strip()]
    q = set(terms(expand_query(query)))
    anchor_start = text.find(anchor) if anchor else -1
    if not spans:
        return text[:limit]
    ranking = sorted(range(len(spans)), key=lambda i: (
        -(anchor_start >= 0 and spans[i][0] < anchor_start + len(anchor) and spans[i][1] > anchor_start),
        -len(q.intersection(terms(spans[i][2]))), i))
    selected = []
    size = 0
    for i in ranking:
        part = spans[i][2]
        if len(part) + size <= limit - 5 * len(selected):
            selected.append(i)
            size += len(part)
    if not selected or (anchor_start >= 0 and not any(spans[i][0] < anchor_start + len(anchor) and spans[i][1] > anchor_start for i in selected)):
        return (anchor or text)[:limit]
    return "\n\u2026\n".join(spans[i][2] for i in sorted(selected))
