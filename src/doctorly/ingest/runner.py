"""Run a full load: validate every file, then write in one transaction."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Protocol
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from doctorly.ingest.chunking import (
    Chunk,
    KnowledgeDocument,
    chunk_document,
    load_knowledge_documents,
)
from doctorly.ingest.knowledge import Embedder, check_references, sync_knowledge
from doctorly.ingest.slots import sync_slots
from doctorly.ingest.structured import StructuredData, load_structured, upsert_structured
from doctorly.models import IngestionJob, IngestionJobStatus

logger = logging.getLogger(__name__)


class EmbeddingBackend(Embedder, Protocol):
    max_tokens: int

    def count_tokens(self, text: str) -> int: ...


@dataclass
class PreparedData:
    structured: StructuredData
    documents: list[KnowledgeDocument] = field(default_factory=list)
    chunks: list[Chunk] = field(default_factory=list)


def prepare(
    data_dir: Path,
    *,
    count_tokens: Callable[[str], int] | None,
    max_tokens: int = 240,
) -> PreparedData:
    """Read and validate everything. Raises before anything is written."""
    structured = load_structured(data_dir / "structured")
    prepared = PreparedData(structured=structured)
    if count_tokens is None:
        return prepared
    knowledge_dir = data_dir / "knowledge"
    prepared.documents = load_knowledge_documents(knowledge_dir)
    check_references(
        prepared.documents,
        branch_keys={branch.key for branch in structured.branches},
        department_keys={department.key for department in structured.departments},
    )
    for document in prepared.documents:
        prepared.chunks.extend(chunk_document(document, count_tokens, max_tokens=max_tokens))
    too_long = [chunk for chunk in prepared.chunks if chunk.token_count > max_tokens]
    for chunk in too_long:
        logger.warning(
            "%s is %d tokens (limit %d); the model will truncate it",
            chunk.chunk_key,
            chunk.token_count,
            max_tokens,
        )
    return prepared


def run_ingest(
    data_dir: Path,
    *,
    session_factory: Callable[[], Session],
    embedder: EmbeddingBackend | None,
    timezone: ZoneInfo,
    weeks: int = 6,
    now: datetime | None = None,
) -> dict[str, object]:
    """Load data_dir into the database. `embedder=None` skips knowledge."""
    max_tokens = min(240, embedder.max_tokens - 8) if embedder else 240
    prepared = prepare(
        data_dir,
        count_tokens=embedder.count_tokens if embedder else None,
        max_tokens=max_tokens,
    )

    with session_factory() as session:
        job = IngestionJob(source_name=str(data_dir)[:255], status=IngestionJobStatus.RUNNING)
        session.add(job)
        session.commit()
        job_id = job.id

    try:
        with session_factory() as session:
            summary: dict[str, object] = dict(upsert_structured(session, prepared.structured))
            summary["slots"] = sync_slots(session, weeks=weeks, timezone=timezone, now=now)
            if embedder is not None:
                summary["knowledge"] = {
                    "documents": len(prepared.documents),
                    "chunks": len(prepared.chunks),
                    **sync_knowledge(session, prepared.chunks, embedder),
                }
            job = session.get(IngestionJob, job_id)
            job.status = IngestionJobStatus.SUCCEEDED
            job.details = summary
            session.commit()
    except Exception as error:
        with session_factory() as session:
            job = session.get(IngestionJob, job_id)
            if job is not None:
                job.status = IngestionJobStatus.FAILED
                job.error_message = f"{type(error).__name__}: {error}"[:1000]
                session.commit()
        raise

    # Imported here: the agent tools module pulls in the LLM stack.
    from doctorly.agents.tools import clear_catalog_cache

    clear_catalog_cache()
    return summary
