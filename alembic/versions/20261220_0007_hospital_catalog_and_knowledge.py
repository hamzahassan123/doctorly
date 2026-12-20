"""Hospital catalog tables and hybrid-searchable knowledge chunks.

Adds branches, departments, lab tests, radiology services and the
doctor-branch link; extends doctors and availability slots; replaces
faq_documents with knowledge_chunks (pgvector HNSW + full-text GIN).

All data is reloaded from files with `python -m doctorly.ingest`, so the
old faq_documents rows are dropped rather than migrated.

Revision ID: 20261220_0007
Revises: 20261215_0006
Create Date: 2026-12-20
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from pgvector.sqlalchemy import Vector

revision: str = "20261220_0007"
down_revision: Union[str, None] = "20261215_0006"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    ]


def _json_list(name: str) -> sa.Column:
    return sa.Column(name, sa.JSON(), server_default=sa.text("'[]'"), nullable=False)


def _json_object(name: str) -> sa.Column:
    return sa.Column(name, sa.JSON(), server_default=sa.text("'{}'"), nullable=False)


def _active() -> sa.Column:
    return sa.Column(
        "is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False
    )


def upgrade() -> None:
    op.create_table(
        "branches",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("key", sa.String(length=60), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("short_name", sa.String(length=120), nullable=False),
        sa.Column("branch_type", sa.String(length=40), nullable=False),
        sa.Column("is_main", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("beds", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("address", sa.String(length=300), nullable=False),
        sa.Column("city", sa.String(length=80), nullable=False),
        sa.Column("phone", sa.String(length=60), nullable=False),
        sa.Column("emergency_phone", sa.String(length=60), nullable=True),
        sa.Column("whatsapp", sa.String(length=60), nullable=True),
        sa.Column("email", sa.String(length=200), nullable=True),
        _json_object("opd_hours"),
        _json_object("lab_collection_hours"),
        sa.Column(
            "emergency_24h", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        _json_list("facilities"),
        _json_list("services"),
        _active(),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_branches")),
        sa.UniqueConstraint("key", name=op.f("uq_branches_key")),
    )

    op.create_table(
        "departments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("key", sa.String(length=60), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("specialty", sa.String(length=120), nullable=False),
        _json_list("branch_keys"),
        _json_list("aliases"),
        _json_list("services"),
        _active(),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_departments")),
        sa.UniqueConstraint("key", name=op.f("uq_departments_key")),
        sa.UniqueConstraint("specialty", name=op.f("uq_departments_specialty")),
    )

    with op.batch_alter_table("doctors") as batch:
        batch.add_column(sa.Column("key", sa.String(length=80), nullable=True))
        batch.add_column(sa.Column("department_id", sa.Uuid(), nullable=True))
        batch.add_column(sa.Column("grade", sa.String(length=60), nullable=True))
        batch.add_column(sa.Column("title", sa.String(length=200), nullable=True))
        batch.add_column(sa.Column("gender", sa.String(length=10), nullable=True))
        batch.add_column(sa.Column("experience_years", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("fee_pkr", sa.Integer(), nullable=True))
        batch.add_column(
            sa.Column(
                "online_consultation",
                sa.Boolean(),
                server_default=sa.text("false"),
                nullable=False,
            )
        )
        batch.add_column(_json_list("qualifications"))
        batch.add_column(_json_list("languages"))
        batch.add_column(_json_list("interests"))
        batch.add_column(_json_list("schedule"))
        batch.create_unique_constraint(op.f("uq_doctors_key"), ["key"])
        batch.create_foreign_key(
            op.f("fk_doctors_department_id_departments"),
            "departments",
            ["department_id"],
            ["id"],
            ondelete="SET NULL",
        )

    op.create_table(
        "doctor_branches",
        sa.Column("doctor_id", sa.Uuid(), nullable=False),
        sa.Column("branch_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["doctor_id"],
            ["doctors.id"],
            name=op.f("fk_doctor_branches_doctor_id_doctors"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["branch_id"],
            ["branches.id"],
            name=op.f("fk_doctor_branches_branch_id_branches"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("doctor_id", "branch_id", name=op.f("pk_doctor_branches")),
    )

    with op.batch_alter_table("availability_slots") as batch:
        batch.add_column(sa.Column("branch_id", sa.Uuid(), nullable=True))
        batch.create_foreign_key(
            op.f("fk_availability_slots_branch_id_branches"),
            "branches",
            ["branch_id"],
            ["id"],
            ondelete="RESTRICT",
        )

    op.create_table(
        "lab_tests",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("code", sa.String(length=40), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("category", sa.String(length=80), nullable=False),
        sa.Column("sample_type", sa.String(length=120), nullable=False),
        sa.Column("fasting_required", sa.Boolean(), nullable=False),
        sa.Column("fasting_hours", sa.Integer(), nullable=False),
        sa.Column("turnaround", sa.String(length=80), nullable=False),
        sa.Column("price_pkr", sa.Integer(), nullable=False),
        sa.Column("home_collection", sa.Boolean(), nullable=False),
        _json_list("branch_keys"),
        _json_list("aliases"),
        _active(),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_lab_tests")),
        sa.UniqueConstraint("code", name=op.f("uq_lab_tests_code")),
    )

    op.create_table(
        "radiology_services",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("code", sa.String(length=40), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("modality", sa.String(length=60), nullable=False),
        sa.Column("body_part", sa.String(length=120), nullable=False),
        sa.Column("contrast", sa.Boolean(), nullable=False),
        sa.Column("preparation_summary", sa.Text(), nullable=False),
        sa.Column("duration_minutes", sa.Integer(), nullable=False),
        sa.Column("report_turnaround", sa.String(length=80), nullable=False),
        sa.Column("appointment_required", sa.Boolean(), nullable=False),
        sa.Column("price_pkr", sa.Integer(), nullable=False),
        _json_list("branch_keys"),
        _json_list("aliases"),
        _active(),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_radiology_services")),
        sa.UniqueConstraint("code", name=op.f("uq_radiology_services_code")),
    )

    op.create_table(
        "knowledge_chunks",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("chunk_key", sa.String(length=200), nullable=False),
        sa.Column("doc_id", sa.String(length=120), nullable=False),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("section_title", sa.String(length=255), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("embed_text", sa.Text(), nullable=False),
        sa.Column("source", sa.String(length=255), nullable=False),
        sa.Column("doc_type", sa.String(length=40), nullable=False),
        sa.Column("category", sa.String(length=60), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("branches", sa.String(length=255), nullable=False),
        sa.Column("departments", sa.String(length=500), nullable=False),
        sa.Column("effective_from", sa.Date(), nullable=True),
        sa.Column("effective_to", sa.Date(), nullable=True),
        _json_object("metadata"),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("token_count", sa.Integer(), nullable=False),
        sa.Column("embedding_model", sa.String(length=120), nullable=False),
        sa.Column("embedding", Vector(384), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_knowledge_chunks")),
        sa.UniqueConstraint("chunk_key", name=op.f("uq_knowledge_chunks_chunk_key")),
    )
    op.create_index("ix_knowledge_chunks_doc_id", "knowledge_chunks", ["doc_id"])
    op.create_index("ix_knowledge_chunks_status", "knowledge_chunks", ["status"])
    op.create_index(
        "ix_knowledge_chunks_embedding_hnsw",
        "knowledge_chunks",
        ["embedding"],
        postgresql_using="hnsw",
        postgresql_ops={"embedding": "vector_cosine_ops"},
        postgresql_with={"m": 16, "ef_construction": 64},
    )
    # Keyword half of hybrid search. The query must use the same expression,
    # to_tsvector('english', embed_text), for Postgres to use this index.
    op.execute(
        "CREATE INDEX ix_knowledge_chunks_fts ON knowledge_chunks "
        "USING gin (to_tsvector('english', embed_text))"
    )

    op.add_column(
        "ingestion_jobs",
        sa.Column("details", sa.JSON(), server_default=sa.text("'{}'"), nullable=False),
    )

    op.drop_index("ix_faq_documents_embedding_hnsw", table_name="faq_documents")
    op.drop_table("faq_documents")


def downgrade() -> None:
    op.create_table(
        "faq_documents",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("document_key", sa.String(length=150), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("content", sa.String(), nullable=False),
        sa.Column("source", sa.String(length=255), nullable=False),
        _json_object("metadata"),
        sa.Column("embedding", Vector(384), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_faq_documents")),
        sa.UniqueConstraint("document_key", name=op.f("uq_faq_documents_document_key")),
    )
    op.create_index(
        "ix_faq_documents_embedding_hnsw",
        "faq_documents",
        ["embedding"],
        postgresql_using="hnsw",
        postgresql_ops={"embedding": "vector_cosine_ops"},
        postgresql_with={"m": 16, "ef_construction": 64},
    )

    op.drop_column("ingestion_jobs", "details")

    op.execute("DROP INDEX IF EXISTS ix_knowledge_chunks_fts")
    op.drop_index("ix_knowledge_chunks_embedding_hnsw", table_name="knowledge_chunks")
    op.drop_index("ix_knowledge_chunks_status", table_name="knowledge_chunks")
    op.drop_index("ix_knowledge_chunks_doc_id", table_name="knowledge_chunks")
    op.drop_table("knowledge_chunks")
    op.drop_table("radiology_services")
    op.drop_table("lab_tests")

    with op.batch_alter_table("availability_slots") as batch:
        batch.drop_constraint(
            op.f("fk_availability_slots_branch_id_branches"), type_="foreignkey"
        )
        batch.drop_column("branch_id")

    op.drop_table("doctor_branches")

    with op.batch_alter_table("doctors") as batch:
        batch.drop_constraint(
            op.f("fk_doctors_department_id_departments"), type_="foreignkey"
        )
        batch.drop_constraint(op.f("uq_doctors_key"), type_="unique")
        for column in (
            "schedule",
            "interests",
            "languages",
            "qualifications",
            "online_consultation",
            "fee_pkr",
            "experience_years",
            "gender",
            "title",
            "grade",
            "department_id",
            "key",
        ):
            batch.drop_column(column)

    op.drop_table("departments")
    op.drop_table("branches")
