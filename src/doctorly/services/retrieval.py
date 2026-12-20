"""Hybrid retrieval over knowledge chunks: pgvector + Postgres full-text,
merged with Reciprocal Rank Fusion (RRF).

Vector search handles paraphrases ("can my mother stay overnight?");
keyword search handles exact terms the small embedding model is weak on
(HbA1c, OGTT, HRCT, Sehat Card). RRF merges the two ranked lists without
any score calibration. Superseded documents are always excluded.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from langsmith import traceable
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from doctorly.models import KnowledgeChunk
from doctorly.services.embeddings import EmbeddingService, get_embedding_service

RRF_K = 60
# Brand words appear in every chunk's header, so they carry no signal.
_KEYWORD_STOPWORDS = frozenset({"beacon"})
_TOKEN = re.compile(r"[a-z0-9]+")


@dataclass(frozen=True)
class RankedChunk:
    chunk: KnowledgeChunk
    score: float
    vector_rank: int | None
    keyword_rank: int | None
    distance: float | None


def reciprocal_rank_fusion(
    rankings: Sequence[Sequence[object]], *, k: int = RRF_K
) -> dict[object, float]:
    """score(item) = sum over lists of 1 / (k + rank), rank starting at 1."""
    scores: dict[object, float] = {}
    for ranking in rankings:
        for rank, item in enumerate(ranking, start=1):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + rank)
    return scores


def keyword_query(text: str) -> str | None:
    """Turn free text into an OR tsquery string: 'lipid | profile | fast'.

    Only [a-z0-9] tokens survive, so user input can never inject tsquery
    operators. Postgres drops English stop words itself.
    """
    tokens = [
        token
        for token in dict.fromkeys(_TOKEN.findall(text.casefold()))
        if len(token) >= 2 and token not in _KEYWORD_STOPWORDS
    ]
    return " | ".join(tokens[:24]) or None


class RetrievalService:
    def __init__(
        self,
        session: Session,
        embedding_service: EmbeddingService | None = None,
    ) -> None:
        self.session = session
        self.embedding_service = embedding_service or get_embedding_service()

    @traceable
    def search_faq(
        self,
        query: str,
        limit: int = 4,
        max_distance: float | None = None,
        *,
        branch: str | None = None,
        keyword_distance_margin: float = 0.25,
        candidates: int = 20,
    ) -> list[KnowledgeChunk]:
        """Best knowledge chunks for a patient question (current documents only).

        A chunk is kept when its vector distance is within max_distance, or
        when keyword search also found it and the distance is within
        max_distance + keyword_distance_margin: an exact-term hit may rank
        low on meaning alone, but unrelated text is still rejected.
        """
        filters: list[ColumnElement[bool]] = [KnowledgeChunk.status == "current"]
        if branch:
            filters.append(
                KnowledgeChunk.branches.like("%|all|%")
                | KnowledgeChunk.branches.like(f"%|{branch}|%")
            )
        ranked = self.search_hybrid(
            query, filters=filters, limit=limit, candidates=candidates
        )
        kept = []
        for item in ranked:
            if max_distance is None or item.distance is None:
                kept.append(item.chunk)
                continue
            allowed = max_distance + (
                keyword_distance_margin if item.keyword_rank is not None else 0.0
            )
            if item.distance <= allowed:
                kept.append(item.chunk)
        return kept

    def search_hybrid(
        self,
        query: str,
        *,
        filters: Sequence[ColumnElement[bool]] = (),
        limit: int = 4,
        candidates: int = 20,
    ) -> list[RankedChunk]:
        normalized = query.strip()
        if not normalized:
            raise ValueError("Search query cannot be empty")
        if not 1 <= limit <= 50:
            raise ValueError("Search limit must be between 1 and 50")

        query_embedding = self.embedding_service.embed_text(normalized)
        distance = KnowledgeChunk.embedding.cosine_distance(query_embedding)
        vector_rows = self.session.execute(
            select(KnowledgeChunk, distance.label("distance"))
            .where(*filters)
            .order_by(distance)
            .limit(candidates)
        ).all()
        distances = {row.KnowledgeChunk.id: float(row.distance) for row in vector_rows}
        chunks = {row.KnowledgeChunk.id: row.KnowledgeChunk for row in vector_rows}
        vector_ids = [row.KnowledgeChunk.id for row in vector_rows]

        keyword_ids: list[object] = []
        tsquery_text = keyword_query(normalized)
        if tsquery_text and self.session.get_bind().dialect.name == "postgresql":
            # Must match the GIN expression index in the migration exactly.
            document = func.to_tsvector("english", KnowledgeChunk.embed_text)
            tsquery = func.to_tsquery("english", tsquery_text)
            keyword_rows = self.session.execute(
                select(KnowledgeChunk, distance.label("distance"))
                .where(document.op("@@")(tsquery), *filters)
                .order_by(func.ts_rank_cd(document, tsquery).desc())
                .limit(candidates)
            ).all()
            for row in keyword_rows:
                chunks.setdefault(row.KnowledgeChunk.id, row.KnowledgeChunk)
                distances.setdefault(row.KnowledgeChunk.id, float(row.distance))
                keyword_ids.append(row.KnowledgeChunk.id)

        scores = reciprocal_rank_fusion([vector_ids, keyword_ids])
        vector_rank = {chunk_id: rank for rank, chunk_id in enumerate(vector_ids, start=1)}
        keyword_rank = {chunk_id: rank for rank, chunk_id in enumerate(keyword_ids, start=1)}
        ordered = sorted(scores, key=lambda chunk_id: (-scores[chunk_id], distances[chunk_id]))
        return [
            RankedChunk(
                chunk=chunks[chunk_id],
                score=scores[chunk_id],
                vector_rank=vector_rank.get(chunk_id),
                keyword_rank=keyword_rank.get(chunk_id),
                distance=distances.get(chunk_id),
            )
            for chunk_id in ordered[:limit]
        ]
