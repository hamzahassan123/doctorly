"""Sync chunked knowledge documents into knowledge_chunks.

A chunk is re-embedded only when its embed text or the embedding model
changed (content_hash). Metadata such as status or branches is always
refreshed, because it can change without the text changing. Chunks of
sections or documents that no longer exist are deleted: the files are the
source of truth.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from doctorly.ingest.chunking import Chunk, KnowledgeDocument, KnowledgeFormatError
from doctorly.models import KnowledgeChunk


class Embedder(Protocol):
    model_name: str

    def embed_texts(self, texts: list[str]) -> list[list[float]]: ...


def _pipe(values: Iterable[str]) -> str:
    return "|" + "|".join(values) + "|"


def check_references(
    documents: list[KnowledgeDocument],
    *,
    branch_keys: set[str],
    department_keys: set[str],
) -> None:
    """Every branch and department named in front matter must exist."""
    errors: list[str] = []
    doc_ids = {document.doc_id for document in documents}
    for document in documents:
        for key in document.branches:
            if key != "all" and key not in branch_keys:
                errors.append(f"{document.source}: unknown branch {key!r}")
        for key in document.departments:
            if key not in department_keys:
                errors.append(f"{document.source}: unknown department {key!r}")
        superseded_by = document.metadata.get("superseded_by")
        if superseded_by and superseded_by not in doc_ids:
            errors.append(f"{document.source}: superseded_by {superseded_by!r} not found")
        if document.status == "superseded" and not superseded_by:
            errors.append(f"{document.source}: superseded documents need superseded_by")
    if errors:
        raise KnowledgeFormatError("\n".join(errors))


def _values(chunk: Chunk, model_name: str) -> dict[str, object]:
    document = chunk.document
    return {
        "doc_id": chunk.doc_id,
        "chunk_index": chunk.chunk_index,
        "title": document.title,
        "section_title": chunk.section_title[:255],
        "content": chunk.content,
        "embed_text": chunk.embed_text,
        "source": document.source,
        "doc_type": document.doc_type,
        "category": document.category,
        "status": document.status,
        "branches": _pipe(document.branches),
        "departments": _pipe(document.departments),
        "effective_from": document.effective_from,
        "effective_to": document.effective_to,
        "metadata_json": dict(document.metadata),
        "content_hash": chunk.content_hash(model_name),
        "token_count": chunk.token_count,
        "embedding_model": model_name,
    }


def sync_knowledge(
    session: Session, chunks: list[Chunk], embedder: Embedder
) -> dict[str, int]:
    existing = {row.chunk_key: row for row in session.scalars(select(KnowledgeChunk)).all()}
    counts = {"embedded": 0, "metadata_updated": 0, "unchanged": 0, "deleted": 0}

    to_embed: list[tuple[Chunk, dict[str, object]]] = []
    for chunk in chunks:
        values = _values(chunk, embedder.model_name)
        row = existing.get(chunk.chunk_key)
        if row is None or row.content_hash != values["content_hash"]:
            to_embed.append((chunk, values))
            continue
        changed = False
        for name, value in values.items():
            if getattr(row, name) != value:
                setattr(row, name, value)
                changed = True
        counts["metadata_updated" if changed else "unchanged"] += 1

    embeddings = embedder.embed_texts([chunk.embed_text for chunk, _ in to_embed])
    for (chunk, values), embedding in zip(to_embed, embeddings, strict=True):
        row = existing.get(chunk.chunk_key)
        if row is None:
            session.add(KnowledgeChunk(chunk_key=chunk.chunk_key, embedding=embedding, **values))
        else:
            for name, value in values.items():
                setattr(row, name, value)
            row.embedding = embedding
        counts["embedded"] += 1

    wanted = {chunk.chunk_key for chunk in chunks}
    for key, row in existing.items():
        if key not in wanted:
            session.delete(row)
            counts["deleted"] += 1
    session.flush()
    return counts
