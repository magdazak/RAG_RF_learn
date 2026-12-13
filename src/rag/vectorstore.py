"""
Vector store module for storing and querying embeddings using ChromaDB.

Exposes three main functions:
  - build_vectorstore()     : persist embedded chunks to a local ChromaDB collection
  - query_vectorstore()     : embed a query and retrieve the top-k similar chunks
  - query_and_generate()    : retrieve chunks and synthesize a concise answer using LLM

This code is using ChromaDB in persistent client mode, meaning:
1. No separate server needed - ChromaDB runs embedded in your Python application
2. Automatic start - It starts when you run rag_cli.py
3. Local storage - Data persists to the ./chroma_db directory
"""

import logging
import re
import uuid
import chromadb
import ollama
from typing import Dict, Iterator, List, Optional, Tuple, Union
from src.rag.embeddings import get_embedding, DEFAULT_EMBED_MODEL

logger = logging.getLogger(__name__)

DEFAULT_GENERATION_MODEL = "llama3.1:8b"


def build_vectorstore(
    embedded_chunks: List[Dict],
    collection_name: str = "product_docs",
    persist_dir: str = "./chroma_db",
    doc_id: Optional[str] = None,
) -> None:
    """
    Store embedded chunks inside a persistent ChromaDB collection.

    Each chunk must already contain an 'embedding' field (output of embed_chunks()).
    Expected chunk structure: {"text": str, "heading": str | None, "embedding": List[float]}

    IDs are namespaced per-document as "{doc_id}_chunk_{i}". This matters because
    ChromaDB upserts REPLACE any existing record with the same id: without a
    document-specific prefix, chunk_0/chunk_1/... from DIFFERENT documents would
    collide and silently overwrite each other whenever two docs happened to have
    chunks at the same index (e.g. two 8-chunk PDFs both produce "chunk_0".."chunk_7").

    Passing the SAME doc_id again (e.g. reprocessing the same file with --force)
    intentionally overwrites that document's previous chunks - this preserves the
    "safe to call repeatedly" / idempotent-upsert behavior, but now scoped per
    document instead of colliding across documents.

    Parameters:
        embedded_chunks  (List[Dict]): Chunks enriched with embeddings.
        collection_name  (str):        ChromaDB collection name.
        persist_dir      (str):        Directory where ChromaDB persists its data.
        doc_id           (str | None): Stable identifier for the source document
                                        (e.g. filename without extension). If not
                                        provided, a random UUID is used (chunks will
                                        never collide, but reprocessing the same
                                        document won't overwrite old chunks either -
                                        pass a stable doc_id to get that behavior).
    """
    client = chromadb.PersistentClient(path=persist_dir)
    collection = client.get_or_create_collection(name=collection_name)

    prefix = doc_id or uuid.uuid4().hex

    ids         = [f"{prefix}_chunk_{i}"      for i, _ in enumerate(embedded_chunks)]
    embeddings  = [c["embedding"]             for c in embedded_chunks]
    documents   = [c.get("text", "")          for c in embedded_chunks]
    metadatas   = [{**c.get("metadata", {}), "heading": c.get("heading") or ""} for c in embedded_chunks]

    collection.upsert(
        ids=ids,
        embeddings=embeddings,
        documents=documents,
        metadatas=metadatas,
    )

    logger.info(
        "Stored %d chunk(s) in collection '%s' at '%s' (doc_id='%s').",
        len(embedded_chunks), collection_name, persist_dir, prefix,
    )


def build_where(**filters: Optional[str]) -> Optional[Dict]:
    """Build a ChromaDB `where` clause from non-empty equality filters (None if there are none)."""
    conds = [{k: v} for k, v in filters.items() if v]
    if not conds:
        return None
    return conds[0] if len(conds) == 1 else {"$and": conds}


def build_where_document(contains: Optional[str] = None) -> Optional[Dict]:
    """Build a ChromaDB `where_document` clause: exact, case-sensitive substring match on the chunk text."""
    return {"$contains": contains} if contains else None


_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "does", "for", "from",
    "how", "i", "in", "is", "it", "of", "on", "or", "the", "to", "us", "we", "what",
    "which", "with", "keyword", "keywords", "test", "tests", "case", "cases", "there",
}
MAX_LEXICAL_HITS = 6
RRF_K = 60  # 'reciprocal rank fusion constant' - smoothing value for merging two ranked lists: a hit at rank r scores 1/(RRF_K + r). Higher = ranks matter less.

# Deterministic query expansion for the lexical name match: a question word also matches keyword
# names containing any word of its group (e.g. "restart" finds "Stop ..." / "Start ..." keywords).
_SYNONYM_GROUPS = [
    {"restart", "restarts", "restarting", "reboot", "stop", "start"},
    {"stop", "stops", "stopping", "shutdown", "halt"},
    {"start", "starts", "starting", "launch"},
]


def _expand_word(word: str) -> set:
    """Return the word plus its synonyms (union of every group containing it)."""
    expanded = {word}
    for group in _SYNONYM_GROUPS:
        if word in group:
            expanded |= group
    return expanded


_RF_TYPES = {"keyword", "testcase", "locator", "python_keyword"}

RF_SYSTEM_PROMPT = """You are an assistant for a Robot Framework test project. Answer ONLY from the context below.
Each context item starts with a header line "File / Keyword name" - take the file and keyword name from that header.
Rules:
- Write keyword names exactly as in the header, WITHOUT arguments (no "timeout=5 min").
- List only keywords that themselves perform the requested action. Never list keywords that merely appear called inside another keyword's body.
- Always fill in the real file name from the header. Never write the word "file" as a placeholder.
- If nothing in the context matches, reply only: "No matching keyword found in the context."
- If the question is about ONE named keyword (its arguments, parameters, purpose, steps), describe it in the Answer using that keyword's own [Arguments], [Documentation] and body lines. If it has no [Arguments] line, say it takes no arguments.
- ALWAYS reply in exactly this Markdown format, with all three section titles:

**Answer:** one or two sentences.

**Keywords:**
- `Keyword name` (`FileName`) - one-line purpose

**Related:** other relevant keywords from the context as `Keyword name` (`FileName`), or "none".

Example of the format (the names are made up):

**Answer:** To restart the service use the two keywords below.

**Keywords:**
- `Stop Service` (`CommonShare`) - stops the service
- `Start Service` (`CommonShare`) - starts the service and waits until it is up

**Related:** `Clean database` (`CommonShare`)"""


def _lexical_name_matches(collection, query_text: str, where, where_document) -> List[Dict]:
    """
    Find keyword/test chunks whose `name` has a word starting with EACH meaningful word of the question.

    Complements embedding search, which can miss vague questions even when a
    keyword with an obviously matching name exists. Needs at least 2 meaningful
    words, to avoid flooding results with single-word matches. Returns at most
    MAX_LEXICAL_HITS chunks (shortest names first = most specific), with
    distance=None and "match": "lexical".
    """
    words = [w for w in re.findall(r"[a-z0-9_]+", query_text.lower()) if w not in _STOPWORDS]
    padded_query = " " + " ".join(re.findall(r"[a-z0-9_]+", query_text.lower())) + " "
    if len(padded_query) < 7:
        return []

    hits = []
    page, offset = 5000, 0
    while True:
        data = collection.get(
            where=where or None,
            where_document=where_document or None,
            include=["metadatas"],
            limit=page,
            offset=offset,
        )
        for cid, meta in zip(data["ids"], data["metadatas"]):
            if meta.get("type") not in ("keyword", "testcase", "python_keyword"):
                continue
            name_words = re.findall(r"[a-z0-9_]+", (meta.get("name") or "").lower())
            # 1) the whole name appears in the question (e.g. "...needed for 'Stop Net' keyword?")
            name_norm = " ".join(name_words)
            phrase = len(name_norm) >= 5 and f" {name_norm} " in padded_query
            # 2) every meaningful question word (or one of its synonyms) is part of the name (needs >= 2 words)
            all_words = len(words) >= 2 and all(
                any(s in n for s in _expand_word(w) for n in name_words) for w in words
            )
            if phrase or all_words:
                hits.append((0 if phrase else 1, len(name_words), cid, meta))
        if len(data["ids"]) < page:
            break
        offset += page

    # Exact-name mentions first, then shortest names (= most specific).
    hits.sort(key=lambda h: (h[0], h[1]))
    hits = hits[:MAX_LEXICAL_HITS]
    if not hits:
        return []

    # Chunk texts are fetched only for the few winners, not for the whole collection.
    fetched = collection.get(ids=[h[2] for h in hits], include=["documents"])
    texts = dict(zip(fetched["ids"], fetched["documents"]))
    return [
        {"id": cid, "text": texts[cid], "heading": m.get("heading", ""), "distance": None,
         "metadata": dict(m), "match": "lexical"}
        for _, _, cid, m in hits
    ]


def query_vectorstore(
    query_text: str,
    collection_name: str = "product_docs",
    persist_dir: str = "./chroma_db",
    n_results: int = 5,
    model: str = DEFAULT_EMBED_MODEL,
    where: Optional[Dict] = None,
    where_document: Optional[Dict] = None,
) -> List[Dict]:
    """
    Embed a query string and return the top-k most similar chunks.

    Parameters:
        query_text      (str): Natural-language question or search phrase.
        collection_name (str): ChromaDB collection to search.
        persist_dir     (str): Directory where ChromaDB data is stored.
        n_results       (int): Number of top results to return.
        model           (str): Ollama model used to embed the query.
        where           (dict | None): Optional ChromaDB metadata filter (see build_where()).
        where_document  (dict | None): Optional text filter, e.g. {"$contains": "kc-login"} (see build_where_document()).

    Returns:
        List[Dict]: Each dict contains:
            {"text": str, "heading": str, "distance": float, "metadata": dict}
        Sorted from most to least similar (lowest distance first).
    """
    client     = chromadb.PersistentClient(path=persist_dir)
    collection = client.get_or_create_collection(name=collection_name)

    query_embedding = get_embedding(query_text, model=model)

    results = collection.query(
        query_embeddings=[query_embedding],
        n_results=n_results,
        where=where or None,
        where_document=where_document or None,
        include=["documents", "metadatas", "distances"],
    )

    output = []
    for cid, text, meta, dist in zip(
        results["ids"][0],
        results["documents"][0],
        results["metadatas"][0],
        results["distances"][0],
    ):
        output.append({
            "id":       cid,
            "text":     text,
            "heading":  meta.get("heading", ""),
            "distance": dist,
            "metadata": dict(meta),
            "match":    "vector",
        })

    lexical = _lexical_name_matches(collection, query_text, where, where_document)
    return _fuse_rankings(output, lexical, n_results)


def _fuse_rankings(vector_hits: List[Dict], lexical_hits: List[Dict], n_results: int) -> List[Dict]:
    """
    Merge vector and lexical hits with reciprocal rank fusion (RRF).

    Each hit gets sum(1 / (RRF_K + rank)) over the lists it appears in, normalized to 0-1
    (1.0 = top of both lists). Chunks found by both methods rank highest and are marked
    match="both". Returns at most n_results hits, best first, each with a "score".
    """
    fused: Dict[str, Dict] = {}
    for hits in (vector_hits, lexical_hits):
        for rank, hit in enumerate(hits, start=1):
            entry = fused.get(hit["id"])
            if entry is None:
                entry = fused[hit["id"]] = {**hit, "score": 0.0}
            elif entry["match"] != hit["match"]:
                entry["match"] = "both"
                if entry.get("distance") is None:
                    entry["distance"] = hit.get("distance")
            entry["score"] += 1.0 / (RRF_K + rank)

    max_score = 2.0 / (RRF_K + 1) if lexical_hits else 1.0 / (RRF_K + 1)
    ranked = sorted(fused.values(), key=lambda h: h["score"], reverse=True)[:n_results]
    for hit in ranked:
        hit["score"] = round(hit["score"] / max_score, 4)
    return ranked


REWRITE_PROMPT = """Rewrite the follow-up question as one standalone question, using the conversation for context.
Rules:
- Keep product, keyword and file names exactly as written.
- If the follow-up is already understandable on its own, return it unchanged.
- Output ONLY the question, nothing else.

Conversation:
{history}

Follow-up question: {question}

Standalone question:"""

_HISTORY_ANSWER_CHARS = 400
_MAX_REWRITE_CHARS = 400


def rewrite_question(
    question: str,
    history: List[Tuple[str, str]],
    generation_model: str = DEFAULT_GENERATION_MODEL,
) -> str:
    """
    Turn a follow-up question into a standalone one using the chat history.

    Returns the original question when there is no history or the LLM call fails
    or returns something unusable.
    """
    if not history:
        return question

    lines = []
    for q, a in history:
        short = a if len(a) <= _HISTORY_ANSWER_CHARS else a[:_HISTORY_ANSWER_CHARS].rstrip() + "..."
        lines.append(f"User: {q}\nAssistant: {short}")
    prompt = REWRITE_PROMPT.format(history="\n".join(lines), question=question)

    try:
        response = ollama.generate(
            model=generation_model,
            prompt=prompt,
            stream=False,
            options={"temperature": 0},
        )
        rewritten = response["response"].strip().strip('"').strip()
    except Exception as e:
        logger.warning(f"Question rewrite failed, using original: {e}")
        return question

    # Keep only the first line; reject empty or runaway output.
    rewritten = rewritten.splitlines()[0].strip() if rewritten else ""
    if not rewritten or len(rewritten) > _MAX_REWRITE_CHARS:
        return question
    return rewritten


def build_prompt(
    query_text: str,
    chunks: List[Dict],
    use_web_search: bool = False,
    system_prompt: Optional[str] = None,
) -> Optional[str]:
    """
    Build the LLM prompt from retrieved chunks (plus optional web results).

    Returns None when there is no context at all. Uses RF_SYSTEM_PROMPT automatically when
    `system_prompt` is None and the chunks are Robot Framework keywords/tests.
    """
    context_parts = []

    if chunks:
        context_parts.append("=== FROM YOUR DOCUMENTS ===")
        for chunk in chunks:
            if chunk.get("heading"):
                context_parts.append(f"**{chunk['heading']}**\n{chunk['text']}")
            else:
                context_parts.append(chunk["text"])

    if use_web_search:
        from src.rag.web_search import search_web
        web_results = search_web(query_text, max_results=3)

        if web_results:
            context_parts.append("\n=== FROM WEB SEARCH ===")
            for result in web_results:
                context_parts.append(f"{result['text']}\nSource: {result['source']}")

    if not context_parts:
        return None

    context = "\n\n".join(context_parts)

    if system_prompt is None and any(
        (c.get("metadata") or {}).get("type") in _RF_TYPES for c in chunks
    ):
        system_prompt = RF_SYSTEM_PROMPT

    if system_prompt:
        return f"""{system_prompt}

Context:
{context}

Question: {query_text}

Answer:"""
    return f"""Based on the following information, provide a concise and direct answer to the question.

{context}

Question: {query_text}

Answer:"""


def stream_answer(prompt: str, generation_model: str = DEFAULT_GENERATION_MODEL) -> Iterator[str]:
    """Yield the LLM answer token by token (Ollama streaming). Errors propagate to the caller."""
    for part in ollama.generate(
        model=generation_model,
        prompt=prompt,
        stream=True,
        options={"temperature": 0},
    ):
        token = part["response"]
        if token:
            yield token


def query_and_generate(
    query_text: str,
    collection_name: str = "product_docs",
    persist_dir: str = "./chroma_db",
    n_results: int = 5,
    embed_model: str = DEFAULT_EMBED_MODEL,
    generation_model: str = DEFAULT_GENERATION_MODEL,
    use_web_search: bool = False,
    return_sources: bool = False,
    where: Optional[Dict] = None,
    where_document: Optional[Dict] = None,
    system_prompt: Optional[str] = None,
) -> Union[str, Tuple[str, List[Dict]]]:
    """
    Query the vector store and generate a concise answer using a local LLM.

    This combines retrieval and generation in one step:
    1. Retrieves top-k relevant chunks from the vector store
    2. Optionally searches the web for additional context
    3. Synthesizes them into a coherent answer using Ollama

    Parameters:
        query_text       (str):  Natural-language question.
        collection_name  (str):  ChromaDB collection to search.
        persist_dir      (str):  Directory where ChromaDB data is stored.
        n_results        (int):  Number of chunks to retrieve for context.
        embed_model      (str):  Ollama model for query embedding.
        generation_model (str):  Ollama model for answer generation.
        use_web_search   (bool): If True, augment with web search results.
                                 ⚠️ WARNING: Sends query to DuckDuckGo servers.
        return_sources    (bool): If True, also return the retrieved chunks
                                 alongside the answer (as a tuple), so callers
                                 (e.g. the API) don't need to run retrieval a
                                 second time just to show sources.
        where            (Optional[Dict]):  Conditions to filter the vector store query.
        where_document   (Optional[Dict]):  Conditions to filter the documents in the vector store query.
        system_prompt    (Optional[str]):  Custom instructions placed before the context. If None, the
                                 default documentation prompt is used, or RF_SYSTEM_PROMPT when the
                                 retrieved chunks are Robot Framework keywords/tests.

    Returns:
        str: A concise answer synthesized from the retrieved chunks.
        Tuple[str, List[Dict]]: (answer, source_chunks) when return_sources=True.
    """
    # Retrieve relevant chunks from vector store
    chunks = query_vectorstore(
        query_text=query_text,
        collection_name=collection_name,
        persist_dir=persist_dir,
        n_results=n_results,
        model=embed_model,
        where=where,
        where_document=where_document,
    )
    
    logger.info(f"Retrieved {len(chunks)} chunks from local vector store")

    prompt = build_prompt(query_text, chunks, use_web_search, system_prompt)
    if prompt is None:
        answer = "No relevant information found to answer this question."
        return (answer, chunks) if return_sources else answer

    # Generate answer using LLM

    try:
        response = ollama.generate(
            model=generation_model,
            prompt=prompt,
            stream=False,
            options={"temperature": 0},
        )
        answer = response["response"].strip()
    except Exception as e:
        logger.error(f"Error generating answer with {generation_model}: {e}")
        answer = "Error: Could not generate an answer. Please try again."

    return (answer, chunks) if return_sources else answer
