"""Hybrid retrieval over the real Beacon Medical knowledge base on PostgreSQL
with the real embedding model. Skipped unless TEST_DATABASE_URL is set."""

import os
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session

from doctorly.ingest.chunking import chunk_document, load_knowledge_documents
from doctorly.ingest.knowledge import sync_knowledge
from doctorly.models import Base, KnowledgeChunk
from doctorly.services.embeddings import get_embedding_service
from doctorly.services.retrieval import RetrievalService

pytestmark = pytest.mark.skipif(
    not os.environ.get("TEST_DATABASE_URL"),
    reason="Set TEST_DATABASE_URL to run PostgreSQL retrieval tests",
)

KNOWLEDGE_DIR = Path(__file__).resolve().parents[2] / "data" / "knowledge"
# The production defaults from Settings.
MAX_DISTANCE = 0.55
KEYWORD_MARGIN = 0.25


@pytest.fixture(scope="module")
def postgres_engine() -> Iterator[Engine]:
    database_url = os.environ.get("TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("Set TEST_DATABASE_URL to run PostgreSQL retrieval tests")

    admin_engine = create_engine(database_url, pool_pre_ping=True)
    with admin_engine.connect() as connection:
        extension_exists = connection.scalar(
            text("SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector')")
        )
    if not extension_exists:
        admin_engine.dispose()
        pytest.fail("pgvector extension is missing; run the Alembic migrations first")

    schema_name = f"doctorly_retrieval_test_{uuid4().hex}"
    with admin_engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema_name}"'))
    test_engine = admin_engine.execution_options(schema_translate_map={None: schema_name})
    try:
        Base.metadata.create_all(test_engine)
        embedder = get_embedding_service()
        chunks = [
            chunk
            for document in load_knowledge_documents(KNOWLEDGE_DIR)
            for chunk in chunk_document(document, embedder.count_tokens)
        ]
        with Session(test_engine) as session:
            sync_knowledge(session, chunks, embedder)
            session.commit()
        yield test_engine
    finally:
        test_engine.dispose()
        with admin_engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema_name}" CASCADE'))
        admin_engine.dispose()


def search(engine: Engine, query: str, **kwargs) -> list[KnowledgeChunk]:
    with Session(engine) as session:
        return RetrievalService(session).search_faq(
            query,
            max_distance=MAX_DISTANCE,
            keyword_distance_margin=KEYWORD_MARGIN,
            **kwargs,
        )


@pytest.mark.parametrize(
    ("query", "expected_doc_id"),
    [
        ("What is the fee if I cancel 5 hours before my appointment?", "policy-appointments"),
        ("Do I need to fast for HbA1c?", "lab-preparation-guide"),
        ("Sehat Card coverage", "policy-insurance"),
        ("ICU visiting hours", "policy-visiting"),
        ("metformin before contrast CT", "radiology-preparation-guide"),
        ("what to bring for first visit", "policy-patient-guidelines"),
        ("parking at G-10", "branches-facilities"),
    ],
)
def test_finds_the_right_document(postgres_engine: Engine, query: str, expected_doc_id: str) -> None:
    results = search(postgres_engine, query)

    assert results, f"nothing kept for {query!r}"
    assert expected_doc_id in {chunk.doc_id for chunk in results[:2]}


def test_superseded_policy_is_never_returned(postgres_engine: Engine) -> None:
    results = search(postgres_engine, "cancel 24 hours before 50 percent fee no-show suspended")

    assert results
    assert all(chunk.status == "current" for chunk in results)
    assert "policy-cancellation-2024" not in {chunk.doc_id for chunk in results}


def test_keyword_search_contributes_for_exact_terms(postgres_engine: Engine) -> None:
    with Session(postgres_engine) as session:
        ranked = RetrievalService(session).search_hybrid(
            "OGTT", filters=[KnowledgeChunk.status == "current"]
        )

    assert ranked[0].keyword_rank is not None
    assert "OGTT" in ranked[0].chunk.content


def test_branch_filter_excludes_other_branches_documents(postgres_engine: Engine) -> None:
    # Visiting rules apply to the inpatient branches only, not the E-11 centre.
    at_e11 = search(postgres_engine, "ICU visiting hours", branch="isb-e11")
    at_g10 = search(postgres_engine, "ICU visiting hours", branch="isb-g10")

    assert "policy-visiting" not in {chunk.doc_id for chunk in at_e11}
    assert "policy-visiting" in {chunk.doc_id for chunk in at_g10}


@pytest.mark.parametrize(
    "query", ["Who won the cricket world cup?", "How do I reset my phone?", "best biryani recipe"]
)
def test_off_topic_questions_return_nothing(postgres_engine: Engine, query: str) -> None:
    assert search(postgres_engine, query) == []
