from __future__ import annotations

from datetime import date, datetime
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    Enum,
    ForeignKey,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    Table,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from doctorly.core.types import UTCDateTime
from doctorly.models.base import Base
from doctorly.models.enums import AppointmentStatus, IngestionJobStatus, UserRole
from pgvector.sqlalchemy import Vector

"""
Container: Enum ek aisi class hai jo fixed values ko apne andar store karti hai aur hum is par loop chala sakte hain.
Data Validation (Gatekeeper): Yeh ek aisi strong guardrail/boundary hai ke tay shuda (pre-defined) values ke ilawa duniya ki koi aur value iske andar ghus hi nahi sakti hai. Agar koi koshish karega, toh system shuru mein hi error de kar rok dega.
"""


# helper function - accept only StrEnum, converts in the list of python-str
def enum_values(enum_type: type[StrEnum]) -> list[str]:
    return [member.value for member in enum_type]


# 2 fields(colums) bnay gay hain
# ya class DB k andr record create or update ko track krny k lia use hoge
class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(  # db k lia rules
        UTCDateTime(),  # column ke type date+time honi chaiya
        nullable=False,  # can't leave empty
        server_default=func.now(),  # bring current server side timee(not on the client side)
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


# Base: database the parent class (which contains all the rules and propertiese that a DB needs)
# Base: batati hai ke kaunsi Python classes database ki tables banengi.
# Base: apny pass aik list maintain krta hai k kis kis na inherit kia hai( User, Appointment,)
# Base.metadata.create_all(bind=engine) > SQLAlchemy base list chk krta hai, jino na inherit kia hota hai, un sab k SQL Tables db main generate kar daita hai
# Mapped: SQLAchemy ke type annotation hai. SQLAlchemy 2.0 ki type annotation hai jo Python type checkers (jaise mypy) aur editor ko batati hai ke is attribute ke andar kis type ki value store hogi (yahan UUID)
# mapped_column(): aik function hai jo batata hai ke kaunsa column database table mein create hoga aur uska type kya hoga. Asal mein yahi function database table ke andar ek physical column create karta hai aur uske rules/constraints set karta hai.
# mapped_column() ke andar 1st parameter: SQLAlchemy Data Type hota hai (jaise Uuid, String, Integer, Boolean, DateTime, etc.).
# Baqi ke parameters (Attributes): Unko arguments ya column options / constraints{rules} kehte hain. Yeh column ki behadd ahem khusosiyat (properties) define karte hain like primary key, unique, nullable, default value, foreign key, etc.


class User(TimestampMixin, Base):
    __tablename__ = "users"

    id: Mapped[UUID] = mapped_column(
        Uuid, primary_key=True, default=uuid4
    )  # QLAlchemy is line ko read karta hai aur isay ek DDL (Data Definition Language) query mein translate kar deta hai (id UUID PRIMARY KEY)
    email: Mapped[str] = mapped_column(String(320), nullable=False, unique=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    """Database mein role naam ka ek column banao jo ek text/string ho (length 20 tak), ismein sirf wahi values aanay do jo UserRole class mein hain (values_callable aur create_constraint ki madad se validation lagao), aur isay khali mat chhorna (nullable=False)."""
    role: Mapped[UserRole] = mapped_column(
        Enum(
            UserRole,
            name="user_role",
            native_enum=False,
            values_callable=enum_values,
            length=20,
            create_constraint=True,
        ),
        nullable=False,
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )

    patient_profile: Mapped[PatientProfile | None] = relationship(
        back_populates="user", uselist=False
    )


"""
back_populates="user"
Yeh dono tables ko aapas mein sync rakhta hai.
Iska matlab hai ke agar aap PatientProfile wali class mein ja kar dekhein ge, toh wahan bhi ek relation hoga jo user ko point kar raha hoga.
uselist=False > aik user ka aik patient profile"""


class PatientProfile(TimestampMixin, Base):
    __tablename__ = "patient_profiles"

    user_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    full_name: Mapped[str] = mapped_column(String(200), nullable=False)
    date_of_birth: Mapped[date | None] = mapped_column(Date)
    phone_number: Mapped[str | None] = mapped_column(String(32))

    user: Mapped[User] = relationship(back_populates="patient_profile")
    appointments: Mapped[list[Appointment]] = relationship(
        back_populates="patient_profile"
    )


def _json_list() -> Any:
    """A JSON column holding a list; empty by default."""
    return mapped_column(JSON, nullable=False, default=list, server_default=text("'[]'"))


class Branch(TimestampMixin, Base):
    """A hospital branch, loaded from data/structured/branches.json."""

    __tablename__ = "branches"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    key: Mapped[str] = mapped_column(String(60), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    short_name: Mapped[str] = mapped_column(String(120), nullable=False)
    branch_type: Mapped[str] = mapped_column(String(40), nullable=False)
    is_main: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    beds: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    address: Mapped[str] = mapped_column(String(300), nullable=False)
    city: Mapped[str] = mapped_column(String(80), nullable=False)
    phone: Mapped[str] = mapped_column(String(60), nullable=False)
    emergency_phone: Mapped[str | None] = mapped_column(String(60))
    whatsapp: Mapped[str | None] = mapped_column(String(60))
    email: Mapped[str | None] = mapped_column(String(200))
    opd_hours: Mapped[dict[str, str]] = mapped_column(
        JSON, nullable=False, default=dict, server_default=text("'{}'")
    )
    lab_collection_hours: Mapped[dict[str, str]] = mapped_column(
        JSON, nullable=False, default=dict, server_default=text("'{}'")
    )
    emergency_24h: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    facilities: Mapped[list[str]] = _json_list()
    services: Mapped[list[str]] = _json_list()
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )


class Department(TimestampMixin, Base):
    """A clinical department; `specialty` is the label doctors are filed under."""

    __tablename__ = "departments"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    key: Mapped[str] = mapped_column(String(60), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    specialty: Mapped[str] = mapped_column(String(120), nullable=False, unique=True)
    branch_keys: Mapped[list[str]] = _json_list()
    aliases: Mapped[list[str]] = _json_list()
    services: Mapped[list[str]] = _json_list()
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )


doctor_branches = Table(
    "doctor_branches",
    Base.metadata,
    Column(
        "doctor_id",
        Uuid,
        ForeignKey("doctors.id", ondelete="CASCADE"),
        primary_key=True,
    ),
    Column(
        "branch_id",
        Uuid,
        ForeignKey("branches.id", ondelete="CASCADE"),
        primary_key=True,
    ),
)


class Doctor(TimestampMixin, Base):
    __tablename__ = "doctors"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    # Stable key from data/structured/doctors.json; NULL for doctors created
    # some other way (tests, old seed data).
    key: Mapped[str | None] = mapped_column(String(80), unique=True)
    display_name: Mapped[str] = mapped_column(String(200), nullable=False)
    specialty: Mapped[str] = mapped_column(String(120), nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )
    department_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("departments.id", ondelete="SET NULL")
    )
    grade: Mapped[str | None] = mapped_column(String(60))
    title: Mapped[str | None] = mapped_column(String(200))
    gender: Mapped[str | None] = mapped_column(String(10))
    experience_years: Mapped[int | None] = mapped_column(Integer)
    fee_pkr: Mapped[int | None] = mapped_column(Integer)
    online_consultation: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    qualifications: Mapped[list[str]] = _json_list()
    languages: Mapped[list[str]] = _json_list()
    interests: Mapped[list[str]] = _json_list()
    # Weekly template the loader expands into availability slots:
    # [{"branch": key, "days": ["mon"], "start": "10:00", "end": "13:00",
    #   "slot_minutes": 20}, ...]
    schedule: Mapped[list[dict[str, Any]]] = _json_list()

    department: Mapped[Department | None] = relationship()
    branches: Mapped[list[Branch]] = relationship(
        secondary=doctor_branches, order_by="Branch.key"
    )
    availability_slots: Mapped[list[AvailabilitySlot]] = relationship(
        back_populates="doctor"
    )


class AvailabilitySlot(Base):
    __tablename__ = "availability_slots"
    __table_args__ = (
        CheckConstraint(
            "ends_at > starts_at", name="ends_after_starts"
        ),  # for data integrity, ensure that the end time is always after the start time
        UniqueConstraint(
            "doctor_id",
            "starts_at",
            "ends_at",
            name="uq_slot_doctor_interval",  # duplicate prevention, ensure that a doctor cannot have overlapping availability slots
        ),
        Index(
            "ix_availability_slots_doctor_starts_at", "doctor_id", "starts_at"
        ),  # performance optimization, create an index on doctor_id and starts_at to speed up queries that filter by these columns
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    doctor_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("doctors.id", ondelete="RESTRICT"), nullable=False
    )
    starts_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    ends_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    branch_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("branches.id", ondelete="RESTRICT")
    )

    doctor: Mapped[Doctor] = relationship(back_populates="availability_slots")
    branch: Mapped[Branch | None] = relationship()
    appointments: Mapped[list[Appointment]] = relationship(
        back_populates="availability_slot"
    )


# Indexes ka use fast search aur unique rules (constraints) enforce karne ke liye hota hai. Indexes database k andar ek alag data structure hota hai jo search ko fast kar deta hai. Agar hum frequently kisi column pe search karte hain, toh us column pe index create karna chahiye.
class Appointment(TimestampMixin, Base):
    __tablename__ = "appointments"
    __table_args__ = (
        Index(
            "uq_appointments_active_slot",
            "availability_slot_id",
            unique=True,
            postgresql_where=text("status IN ('pending_approval', 'confirmed')"),
            sqlite_where=text("status IN ('pending_approval', 'confirmed')"),
        ),
        Index("ix_appointments_patient_status", "patient_id", "status"),
        UniqueConstraint(
            "booking_request_id",
            name="uq_appointments_booking_request_id",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    patient_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("patient_profiles.user_id", ondelete="RESTRICT"),
        nullable=False,
    )
    availability_slot_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("availability_slots.id", ondelete="RESTRICT"),
        nullable=False,
    )
    booking_request_id: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    status: Mapped[AppointmentStatus] = mapped_column(
        Enum(
            AppointmentStatus,
            name="appointment_status",
            native_enum=False,
            values_callable=enum_values,
            length=24,
            create_constraint=True,
        ),
        nullable=False,
    )
    is_flagged: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    flag_reason: Mapped[str | None] = mapped_column(String(40), nullable=True)

    patient_profile: Mapped[PatientProfile] = relationship(
        back_populates="appointments"
    )
    availability_slot: Mapped[AvailabilitySlot] = relationship(
        back_populates="appointments"
    )


class AuditLog(Base):
    __tablename__ = "audit_logs"
    __table_args__ = (
        Index("ix_audit_logs_target_created_at", "target_type", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    actor_user_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    target_type: Mapped[str] = mapped_column(String(80), nullable=False)
    target_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    details: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict, server_default=text("'{}'")
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, server_default=func.now()
    )


class IngestionJob(TimestampMixin, Base):
    __tablename__ = "ingestion_jobs"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    source_name: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[IngestionJobStatus] = mapped_column(
        Enum(
            IngestionJobStatus,
            name="ingestion_job_status",
            native_enum=False,
            values_callable=enum_values,
            length=16,
            create_constraint=True,
        ),
        nullable=False,
    )
    error_message: Mapped[str | None] = mapped_column(String(1000))
    # Counts from the run, e.g. {"doctors": 30, "slots_created": 812}.
    details: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict, server_default=text("'{}'")
    )


class LabTest(TimestampMixin, Base):
    """A laboratory test from data/structured/lab_tests.csv."""

    __tablename__ = "lab_tests"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    code: Mapped[str] = mapped_column(String(40), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    category: Mapped[str] = mapped_column(String(80), nullable=False)
    sample_type: Mapped[str] = mapped_column(String(120), nullable=False)
    fasting_required: Mapped[bool] = mapped_column(Boolean, nullable=False)
    fasting_hours: Mapped[int] = mapped_column(Integer, nullable=False)
    turnaround: Mapped[str] = mapped_column(String(80), nullable=False)
    price_pkr: Mapped[int] = mapped_column(Integer, nullable=False)
    home_collection: Mapped[bool] = mapped_column(Boolean, nullable=False)
    branch_keys: Mapped[list[str]] = _json_list()
    aliases: Mapped[list[str]] = _json_list()
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )


class RadiologyService(TimestampMixin, Base):
    """An imaging or cardiac diagnostic service from radiology_services.csv."""

    __tablename__ = "radiology_services"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    code: Mapped[str] = mapped_column(String(40), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    modality: Mapped[str] = mapped_column(String(60), nullable=False)
    body_part: Mapped[str] = mapped_column(String(120), nullable=False)
    contrast: Mapped[bool] = mapped_column(Boolean, nullable=False)
    preparation_summary: Mapped[str] = mapped_column(Text, nullable=False)
    duration_minutes: Mapped[int] = mapped_column(Integer, nullable=False)
    report_turnaround: Mapped[str] = mapped_column(String(80), nullable=False)
    appointment_required: Mapped[bool] = mapped_column(Boolean, nullable=False)
    price_pkr: Mapped[int] = mapped_column(Integer, nullable=False)
    branch_keys: Mapped[list[str]] = _json_list()
    aliases: Mapped[list[str]] = _json_list()
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )


class KnowledgeChunk(TimestampMixin, Base):
    """One retrievable section of a data/knowledge markdown document.

    `embed_text` (context header + content) is what gets embedded and
    keyword-indexed; `content` is what is shown to the model. Keyword search
    uses to_tsvector('english', embed_text), indexed by a GIN expression
    index created in the migration.
    """

    __tablename__ = "knowledge_chunks"
    __table_args__ = (
        Index(
            "ix_knowledge_chunks_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
            postgresql_with={"m": 16, "ef_construction": 64},
        ),
        Index("ix_knowledge_chunks_doc_id", "doc_id"),
        Index("ix_knowledge_chunks_status", "status"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    chunk_key: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    doc_id: Mapped[str] = mapped_column(String(120), nullable=False)
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    section_title: Mapped[str] = mapped_column(String(255), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    embed_text: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String(255), nullable=False)
    doc_type: Mapped[str] = mapped_column(String(40), nullable=False)
    category: Mapped[str] = mapped_column(String(60), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    # Pipe-delimited keys ("|all|" or "|isb-g10|rwp-saddar|") so a branch
    # filter is a portable LIKE '%|key|%'.
    branches: Mapped[str] = mapped_column(String(255), nullable=False)
    departments: Mapped[str] = mapped_column(String(500), nullable=False)
    effective_from: Mapped[date | None] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSON, nullable=False, default=dict, server_default=text("'{}'")
    )
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    token_count: Mapped[int] = mapped_column(Integer, nullable=False)
    embedding_model: Mapped[str] = mapped_column(String(120), nullable=False)
    embedding: Mapped[list[float]] = mapped_column(Vector(384), nullable=False)


class Conversation(TimestampMixin, Base):
    __tablename__ = "conversations"
    __table_args__ = (
        Index("ix_conversations_patient_updated_at", "patient_id", "updated_at"),
        CheckConstraint(
            "review_status IN ('active', 'pending_review')",
            name="valid_review_status",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    patient_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("patient_profiles.user_id", ondelete="CASCADE"),
        nullable=False,
    )
    thread_id: Mapped[UUID] = mapped_column(
        Uuid, nullable=False, unique=True, default=uuid4
    )
    title: Mapped[str | None] = mapped_column(String(160))
    review_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="active", server_default="active"
    )
    active_turn_id: Mapped[UUID | None] = mapped_column(Uuid)
    active_turn_until: Mapped[datetime | None] = mapped_column(UTCDateTime())
    messages: Mapped[list[ConversationMessage]] = relationship(
        back_populates="conversation",
        cascade="all, delete-orphan",
        order_by="ConversationMessage.created_at",
    )


class ConversationMessage(Base):
    __tablename__ = "conversation_messages"
    __table_args__ = (
        CheckConstraint(
            "role IN ('user', 'assistant', 'staff')",
            name="valid_message_role",
        ),
        UniqueConstraint(
            "conversation_id",
            "client_message_id",
            name="uq_conversation_client_message",
        ),
        Index(
            "ix_conversation_messages_conversation_created_at",
            "conversation_id",
            "created_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    conversation_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
    )
    client_message_id: Mapped[UUID | None] = mapped_column(Uuid)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    metadata_json: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSON, nullable=False, default=dict, server_default=text("'{}'")
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, server_default=func.now()
    )
    conversation: Mapped[Conversation] = relationship(back_populates="messages")


class UserMemory(Base):
    __tablename__ = "user_memories"
    __table_args__ = (
        PrimaryKeyConstraint("patient_id", "key", name="pk_user_memories"),
        UniqueConstraint("patient_id", "key", name="uq_user_memories_patient_key"),
        CheckConstraint(
            "key IN ('preferred_doctor', 'preferred_time_of_day', 'preferred_language')",
            name="valid_user_memory_key",
        ),
    )

    patient_id: Mapped[UUID] = mapped_column(
        Uuid,
        ForeignKey("patient_profiles.user_id", ondelete="CASCADE"),
        nullable=False,
    )
    key: Mapped[str] = mapped_column(String(64), nullable=False)
    value: Mapped[str] = mapped_column(String(200), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
