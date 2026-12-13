"""
Query endpoint - exposes the RAG retrieval + generation pipeline via HTTP.
"""

import json
import logging
import time

from typing import Literal, Optional

from fastapi import APIRouter, Form, HTTPException
from fastapi.responses import StreamingResponse

from src.api.dependencies import CHROMA_PERSIST_DIR, add_chat_turn, clear_chat_session, get_chat_history
from src.api.models import QueryRequest, QueryResponse, SourceInfo
from src.rag.chunking_robot import PROJECTS

logger = logging.getLogger(__name__)

router = APIRouter()

SNIPPET_CHARS = 300


def _split(value: str) -> list:
    """Split a '|'-joined metadata value back into a list."""
    return [v for v in (value or "").split("|") if v]


def _to_source(chunk: dict, include_text: bool) -> SourceInfo:
    """Convert a retrieved chunk into the compact API representation."""
    meta = chunk.get("metadata") or {}
    text = chunk.get("text", "")
    snippet = text if len(text) <= SNIPPET_CHARS else text[:SNIPPET_CHARS].rstrip() + "..."
    return SourceInfo(
        name=meta.get("name") or chunk.get("heading", ""),
        type=meta.get("type", ""),
        project=meta.get("project", ""),
        source_file=meta.get("source_file", ""),
        args=_split(meta.get("args", "")),
        tags=_split(meta.get("tags", "")),
        score=chunk.get("score"),
        distance=chunk.get("distance"),
        match=chunk.get("match", "vector"),
        snippet=snippet,
        text=text if include_text else None,
    )


def _to_http_error(exc: Exception, collection_name: str) -> HTTPException:
    """Map a retrieval/generation exception to the matching HTTP error."""
    if isinstance(exc, ConnectionError):
        logger.exception("Could not reach Ollama")
        return HTTPException(
            status_code=503,
            detail="Ollama service is unavailable. Ensure `ollama serve` is running.",
        )
    if isinstance(exc, ValueError):
        # ChromaDB raises ValueError for non-existent collections in some versions
        logger.warning("Collection lookup failed: %s", exc)
        return HTTPException(status_code=404, detail=f"Collection '{collection_name}' not found.")
    logger.exception("Query processing failed")
    return HTTPException(status_code=500, detail=f"Failed to process the query: {exc}")


def _run_query(
    question: str,
    collection_name: str,
    n_results: int,
    web_search: bool,
    project: str,
    source_file: str,
    type: str,
    contains: str,
    include_text: bool,
    session_id: Optional[str] = None,
) -> QueryResponse:
    """Shared implementation for the form and JSON query endpoints."""
    # Import lazily so the module can be imported without pulling in heavy deps
    # (ollama, embeddings) unless a query is actually made.
    from src.rag.vectorstore import (
        build_where,
        build_where_document,
        query_and_generate,
        rewrite_question,
    )

    start_time = time.time()
    where = build_where(project=project, source_file=source_file, type=type)
    where_document = build_where_document(contains)

    session_id = (session_id or "").strip() or None
    search_question = question
    if session_id:
        # Follow-up handling: make the question standalone before retrieval.
        search_question = rewrite_question(question, get_chat_history(session_id))

    try:
        answer, sources = query_and_generate(
            query_text=search_question,
            collection_name=collection_name,
            persist_dir=CHROMA_PERSIST_DIR,
            n_results=n_results,
            use_web_search=web_search,
            return_sources=True,
            where=where,
            where_document=where_document,
        )
    except Exception as exc:
        raise _to_http_error(exc, collection_name) from exc

    if session_id:
        add_chat_turn(session_id, question, answer)

    return QueryResponse(
        session_id=session_id,
        rewritten_question=search_question if search_question != question else None,
        answer=answer,
        sources=[_to_source(s, include_text) for s in sources],
        processing_time=time.time() - start_time,
        used_web_search=web_search,
    )


def _sse(event: str, payload: dict) -> str:
    """Format one Server-Sent Event."""
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


@router.post("/query/stream", tags=["Query"])
def query_stream(body: QueryRequest) -> StreamingResponse:
    """
    Same input as `POST /query/json`, but the answer is streamed as Server-Sent Events:

    - `meta`  - `{session_id, rewritten_question, sources}` (sent first, before any token)
    - `token` - `{text}` (repeated, one per generated piece of text)
    - `done`  - `{processing_time, used_web_search}`
    - `error` - `{detail}` (only if generation fails after the stream started)

    Retrieval errors (unknown collection, Ollama down) are returned as normal HTTP errors
    before the stream starts. The chat turn is stored only after the full answer was generated.
    """
    from src.rag.vectorstore import (
        build_prompt,
        build_where,
        build_where_document,
        query_vectorstore,
        rewrite_question,
        stream_answer,
    )

    start_time = time.time()
    where = build_where(project=body.project, source_file=body.source_file, type=body.type)
    where_document = build_where_document(body.contains)

    session_id = (body.session_id or "").strip() or None
    search_question = body.question
    if session_id:
        search_question = rewrite_question(body.question, get_chat_history(session_id))

    try:
        chunks = query_vectorstore(
            query_text=search_question,
            collection_name=body.collection_name,
            persist_dir=CHROMA_PERSIST_DIR,
            n_results=body.n_results,
            where=where,
            where_document=where_document,
        )
        prompt = build_prompt(search_question, chunks, use_web_search=body.web_search)
    except Exception as exc:
        raise _to_http_error(exc, body.collection_name) from exc

    def event_stream():
        yield _sse("meta", {
            "session_id": session_id,
            "rewritten_question": search_question if search_question != body.question else None,
            "sources": [_to_source(c, body.include_text).model_dump() for c in chunks],
        })

        parts = []
        try:
            if prompt is None:
                parts.append("No relevant information found to answer this question.")
                yield _sse("token", {"text": parts[0]})
            else:
                for token in stream_answer(prompt):
                    parts.append(token)
                    yield _sse("token", {"text": token})
        except Exception as exc:  # noqa: BLE001 - the stream already started, report in-band
            logger.exception("Streaming generation failed")
            yield _sse("error", {"detail": f"Could not generate an answer: {exc}"})
            return

        if session_id:
            add_chat_turn(session_id, body.question, "".join(parts))

        yield _sse("done", {
            "processing_time": time.time() - start_time,
            "used_web_search": body.web_search,
        })

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/query", response_model=QueryResponse, tags=["Query"])
async def query(
    question: str = Form(..., min_length=1, description="The question to ask"),
    collection_name: str = Form(default="product_docs", description="ChromaDB collection to query"),
    n_results: int = Form(default=5, ge=1, le=50, description="Number of chunks to retrieve"),
    web_search: bool = Form(default=False, description="Enable web search augmentation"),
    project: Literal["", *PROJECTS] = Form(default="", description="Metadata filter (blank = all projects)"),
    source_file: str = Form(default="", examples=[""], description="Metadata filter: source file name"),
    type: Literal["", "keyword", "testcase", "locator", "python_keyword"] = Form(
        default="", description="Metadata filter: chunk type (blank = all)"
    ),
    contains: str = Form(
        default="", examples=[""], description="Only chunks whose text contains this exact (case-sensitive) substring"
    ),
    include_text: bool = Form(default=False, description="Include full chunk text in each source"),
    session_id: str = Form(default="", examples=[""], description="Optional chat session id for follow-up questions"),
) -> QueryResponse:
    """
    Ask a question against a ChromaDB collection and get a generated answer
    along with compact source descriptions.

    Empty optional fields are ignored.
    """
    return _run_query(
        question, collection_name, n_results, web_search,
        project, source_file, type, contains, include_text, session_id,
    )


@router.post("/query/json", response_model=QueryResponse, tags=["Query"])
async def query_json(body: QueryRequest) -> QueryResponse:
    """Same as `POST /query`, but accepts a JSON body (convenient for chat clients)."""
    return _run_query(
        body.question, body.collection_name, body.n_results, body.web_search,
        body.project, body.source_file, body.type, body.contains, body.include_text,
        body.session_id,
    )


@router.delete("/query/session/{session_id}", tags=["Query"])
async def delete_session(session_id: str) -> dict:
    """Forget the chat history of a session."""
    if not clear_chat_session(session_id):
        raise HTTPException(status_code=404, detail="Session not found.")
    return {"session_id": session_id, "deleted": True}
