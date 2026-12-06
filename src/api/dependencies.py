"""
Shared dependencies and in-memory state for the API routes.
"""

import logging
import time
from collections import deque
from pathlib import Path
from typing import Dict, List, Tuple

import chromadb

from src.api.models import ProcessingStatus

logger = logging.getLogger(__name__)

# ChromaDB persistence directory, shared across query/documents/collections routes.
CHROMA_PERSIST_DIR = "./chroma_db"

# Collection that cannot be deleted via the API (safety guard).
DEFAULT_COLLECTION_NAME = "product_docs"

# Cached ChromaDB client (singleton) – avoids re-opening the DB on every request.
_chroma_client: chromadb.ClientAPI | None = None


def get_chroma_client(persist_dir: str = CHROMA_PERSIST_DIR) -> chromadb.ClientAPI:
    """Return a shared ChromaDB PersistentClient, creating it on first call."""
    global _chroma_client
    if _chroma_client is None:
        _chroma_client = chromadb.PersistentClient(path=persist_dir)
        logger.info("ChromaDB client initialised (persist_dir=%s).", persist_dir)
    client = _chroma_client
    return client


def document_exists(doc_id: str, collection_name: str, persist_dir: str = CHROMA_PERSIST_DIR) -> bool:
    """
    Return True if a document with this doc_id already has chunks stored in the collection.

    Probes for the deterministic first chunk id written by build_vectorstore ("{doc_id}_chunk_0").
    A missing collection is treated as "not a duplicate" (and is not created by this check).
    """
    client = get_chroma_client(persist_dir)
    try:
        collection = client.get_collection(name=collection_name)
    except Exception:  # noqa: BLE001 - collection does not exist yet
        return False

    existing = collection.get(ids=[f"{doc_id}_chunk_0"])
    return bool(existing and existing.get("ids"))


# Directory where uploaded PDFs are temporarily stored before processing.
UPLOAD_DIR = Path("uploads")
UPLOAD_DIR.mkdir(exist_ok=True)

# Upload constraints
ALLOWED_EXTENSIONS = {".pdf"}
MAX_FILE_SIZE_BYTES = 50 * 1024 * 1024  # 50 MB

# In-memory job tracking: job_id -> ProcessingStatus
# NOTE: resets on server restart. Swap for persistent storage (SQLite/Redis)
# in production.
jobs: Dict[str, ProcessingStatus] = {}

# job_id -> creation time (epoch seconds), used for TTL cleanup.
# Kept separate from ProcessingStatus so the public API schema stays unchanged.
job_created_at: Dict[str, float] = {}

JOB_TTL_SECONDS = 24 * 60 * 60  # 24 hours


def get_jobs() -> Dict[str, ProcessingStatus]:
    """FastAPI dependency exposing the shared jobs tracking dict."""
    return jobs


def register_job(job_id: str) -> None:
    """Record the creation time of a job for later TTL cleanup."""
    job_created_at[job_id] = time.time()


def cleanup_expired_jobs(ttl_seconds: float = JOB_TTL_SECONDS) -> int:
    """
    Remove job records older than `ttl_seconds`.

    Returns the number of jobs removed. Safe to call periodically
    (e.g. from a background loop started in the app lifespan).
    """
    now = time.time()
    expired = [
        job_id
        for job_id, created_at in job_created_at.items()
        if now - created_at > ttl_seconds
    ]
    for job_id in expired:
        jobs.pop(job_id, None)
        job_created_at.pop(job_id, None)

    if expired:
        logger.info("TTL cleanup: removed %d expired job(s).", len(expired))

    return len(expired)


# --- Chat sessions -------------------------------------------------
# session_id -> last N (question, answer) turns. In memory only: resets on restart.
CHAT_MAX_TURNS = 6
CHAT_TTL_SECONDS = 2 * 60 * 60  # 2 hours of inactivity
CHAT_MAX_SESSIONS = 500  # hard cap so the store cannot grow without bound

chat_sessions: Dict[str, deque] = {}
chat_last_used: Dict[str, float] = {}


def get_chat_history(session_id: str) -> List[Tuple[str, str]]:
    """Return the stored (question, answer) turns of a session (oldest first)."""
    return list(chat_sessions.get(session_id, ()))


def add_chat_turn(session_id: str, question: str, answer: str) -> None:
    """Append a turn to a session, keeping only the last CHAT_MAX_TURNS."""
    cleanup_expired_chat_sessions()
    if session_id not in chat_sessions and len(chat_sessions) >= CHAT_MAX_SESSIONS:
        oldest = min(chat_last_used, key=lambda sid: chat_last_used[sid])
        clear_chat_session(oldest)
    chat_sessions.setdefault(session_id, deque(maxlen=CHAT_MAX_TURNS)).append((question, answer))
    chat_last_used[session_id] = time.time()


def clear_chat_session(session_id: str) -> bool:
    """Delete a session. Returns True if it existed."""
    chat_last_used.pop(session_id, None)
    return chat_sessions.pop(session_id, None) is not None


def cleanup_expired_chat_sessions(ttl_seconds: float = CHAT_TTL_SECONDS) -> int:
    """Remove sessions not used for `ttl_seconds`. Returns the number removed."""
    now = time.time()
    expired = [sid for sid, used in chat_last_used.items() if now - used > ttl_seconds]
    for sid in expired:
        clear_chat_session(sid)
    return len(expired)
