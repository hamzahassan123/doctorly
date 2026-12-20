"""The file loader: validation, chunking, catalog upserts, slot generation
and knowledge sync. Runs on SQLite with a fake embedder."""

import hashlib
import json
import shutil
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from doctorly.ingest import runner
from doctorly.ingest.chunking import (
    KnowledgeFormatError,
    approximate_token_count,
    chunk_document,
    load_knowledge_documents,
    parse_knowledge_document,
)
from doctorly.ingest.knowledge import check_references, sync_knowledge
from doctorly.ingest.slots import planned_slots, sync_slots
from doctorly.ingest.structured import (
    DataValidationError,
    load_structured,
    upsert_structured,
)
from doctorly.models import (
    Appointment,
    AppointmentStatus,
    AvailabilitySlot,
    Base,
    Branch,
    Doctor,
    IngestionJob,
    IngestionJobStatus,
    KnowledgeChunk,
    LabTest,
    PatientProfile,
    User,
    UserRole,
)

DATA_DIR = Path(__file__).resolve().parents[2] / "data"
KARACHI = ZoneInfo("Asia/Karachi")
# A Monday, 09:00 in Karachi.
NOW = datetime(2027, 1, 4, 4, 0, tzinfo=UTC)


class FakeEmbedder:
    model_name = "fake-embedder"
    max_tokens = 256

    def __init__(self) -> None:
        self.embedded: list[str] = []

    def count_tokens(self, text: str) -> int:
        return approximate_token_count(text)

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        self.embedded.extend(texts)
        vectors = []
        for text in texts:
            digest = hashlib.sha256(text.encode()).digest()
            vectors.append([digest[i % len(digest)] / 255 for i in range(384)])
        return vectors


@pytest.fixture
def engine() -> Iterator:
    engine = create_engine(
        "sqlite+pysqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def data_copy(tmp_path: Path) -> Path:
    target = tmp_path / "data"
    shutil.copytree(DATA_DIR, target)
    return target


def _edit_json(path: Path, change) -> None:
    rows = json.loads(path.read_text(encoding="utf-8"))
    change(rows)
    path.write_text(json.dumps(rows), encoding="utf-8")


# --- The real data files -------------------------------------------------


def test_repository_data_files_are_valid() -> None:
    structured = load_structured(DATA_DIR / "structured")
    documents = load_knowledge_documents(DATA_DIR / "knowledge")
    check_references(
        documents,
        branch_keys={b.key for b in structured.branches},
        department_keys={d.key for d in structured.departments},
    )
    chunks = [
        chunk
        for document in documents
        for chunk in chunk_document(document, approximate_token_count)
    ]

    assert len(structured.doctors) >= 30
    assert {document.doc_id for document in documents} >= {
        "policy-appointments",
        "policy-cancellation-2024",
        "lab-preparation-guide",
    }
    assert all(chunk.token_count <= 240 for chunk in chunks)
    assert len({chunk.chunk_key for chunk in chunks}) == len(chunks)


def test_superseded_policy_is_marked_and_points_to_its_replacement() -> None:
    documents = {d.doc_id: d for d in load_knowledge_documents(DATA_DIR / "knowledge")}
    old = documents["policy-cancellation-2024"]
    assert old.status == "superseded"
    assert old.metadata["superseded_by"] == "policy-appointments"
    chunk = chunk_document(old, approximate_token_count)[0]
    assert "SUPERSEDED" in chunk.embed_text.splitlines()[0]


# --- Structured validation -----------------------------------------------


def test_schedule_outside_branch_opd_hours_is_rejected(data_copy: Path) -> None:
    def late_shift(rows):
        rows[0]["schedule"][0]["end"] = "23:30"

    _edit_json(data_copy / "structured" / "doctors.json", late_shift)
    with pytest.raises(DataValidationError, match="outside .* OPD hours"):
        load_structured(data_copy / "structured")


def test_unknown_department_and_duplicate_keys_are_reported(data_copy: Path) -> None:
    def break_rows(rows):
        rows[0]["department"] = "astrology"
        rows[2]["key"] = rows[1]["key"]

    _edit_json(data_copy / "structured" / "doctors.json", break_rows)
    with pytest.raises(DataValidationError) as error:
        load_structured(data_copy / "structured")
    assert "unknown department astrology" in str(error.value)
    assert "duplicate doctor key" in str(error.value)


def test_invalid_csv_values_name_the_row(data_copy: Path) -> None:
    path = data_copy / "structured" / "lab_tests.csv"
    text = path.read_text(encoding="utf-8").replace(
        "LAB-CBC,Complete Blood Count (CBC),Hematology,Blood (EDTA),no,0",
        "LAB-CBC,Complete Blood Count (CBC),Hematology,Blood (EDTA),maybe,0",
    )
    path.write_text(text, encoding="utf-8")
    with pytest.raises(DataValidationError, match=r"LAB-CBC.*fasting_required"):
        load_structured(data_copy / "structured")


# --- Knowledge parsing and chunking --------------------------------------


def _document(body: str, **front: str) -> str:
    meta = {
        "doc_id": "test-doc",
        "title": "Beacon Medical - Test Document",
        "doc_type": "policy",
        "category": "general",
        "status": "current",
        **front,
    }
    lines = "\n".join(f"{key}: {value}" for key, value in meta.items())
    return f"---\n{lines}\n---\n# Test Document\n\n{body}"


def test_front_matter_errors_are_reported() -> None:
    with pytest.raises(KnowledgeFormatError, match="front matter"):
        parse_knowledge_document("# No front matter\n\ntext", "x.md")
    with pytest.raises(KnowledgeFormatError, match="status"):
        parse_knowledge_document(_document("## A\ntext", status="draft"), "x.md")


def test_superseded_document_needs_existing_replacement() -> None:
    document = parse_knowledge_document(
        _document("## A\ntext", status="superseded"), "old.md"
    )
    with pytest.raises(KnowledgeFormatError, match="superseded_by"):
        check_references([document], branch_keys=set(), department_keys=set())


def test_sections_become_chunks_with_a_context_header() -> None:
    words = " ".join(["fasting"] * 60)
    document = parse_knowledge_document(
        _document(f"## First Topic\n{words}.\n\n## Second Topic\n{words}."), "x.md"
    )
    chunks = chunk_document(document, approximate_token_count)

    assert [chunk.section_title for chunk in chunks] == ["First Topic", "Second Topic"]
    assert chunks[0].embed_text.startswith("Beacon Medical | Test Document | First Topic\n")
    assert chunks[0].content.startswith("fasting")
    assert chunks[0].content_hash("model-a") != chunks[0].content_hash("model-b")


def test_short_sections_merge_and_long_sections_split() -> None:
    sentence = "Patients must bring the original CNIC and the referral slip to the counter."
    long_body = "\n\n".join([" ".join([sentence] * 4)] * 6)
    document = parse_knowledge_document(
        _document(f"## Tiny\nShort note.\n\n## Next\n{sentence} {sentence} {sentence}\n\n## Long\n{long_body}"),
        "x.md",
    )
    chunks = chunk_document(document, approximate_token_count, max_tokens=120)

    assert chunks[0].section_title == "Tiny; Next"
    assert "Short note." in chunks[0].content and sentence in chunks[0].content
    long_parts = [chunk for chunk in chunks if chunk.section_title.startswith("Long")]
    assert len(long_parts) > 1
    assert all(chunk.token_count <= 120 for chunk in chunks)
    assert long_parts[0].section_title == "Long (part 1)"


# --- Catalog upserts -----------------------------------------------------


def test_upsert_creates_then_is_idempotent(engine) -> None:
    data = load_structured(DATA_DIR / "structured")
    with Session(engine) as session:
        first = upsert_structured(session, data)
        session.commit()
    with Session(engine) as session:
        second = upsert_structured(session, data)
        session.commit()
        cardiologist = session.scalar(select(Doctor).where(Doctor.key == "dr-kamran-javed"))
        branch_keys = [branch.key for branch in cardiologist.branches]

    assert first["doctors"]["created"] == len(data.doctors)
    assert first["lab_tests"]["created"] == len(data.lab_tests)
    assert all(
        counts == {**counts, "created": 0, "updated": 0, "deactivated": 0}
        for counts in second.values()
    )
    assert cardiologist.specialty == "Cardiology"
    assert cardiologist.fee_pkr == 3500
    assert branch_keys == ["rwp-saddar"]


def test_doctor_without_key_is_adopted_by_name(engine) -> None:
    with Session(engine) as session:
        legacy = Doctor(display_name="Dr. Ayesha Farooq", specialty="Cardiology")
        session.add(legacy)
        session.commit()
        legacy_id = legacy.id
    with Session(engine) as session:
        counts = upsert_structured(session, load_structured(DATA_DIR / "structured"))
        session.commit()
        adopted = session.get(Doctor, legacy_id)

    assert counts["doctors"]["adopted"] == 1
    assert adopted.key == "dr-ayesha-farooq"
    assert adopted.title == "Consultant Cardiologist"


def test_rows_removed_from_files_are_deactivated(engine, data_copy: Path) -> None:
    with Session(engine) as session:
        upsert_structured(session, load_structured(data_copy / "structured"))
        session.commit()
    _edit_json(
        data_copy / "structured" / "doctors.json",
        lambda rows: rows.pop(1),  # dr-tariq-mehmood
    )
    path = data_copy / "structured" / "lab_tests.csv"
    lines = path.read_text(encoding="utf-8").splitlines()
    path.write_text("\n".join(line for line in lines if not line.startswith("LAB-ESR")), encoding="utf-8")

    with Session(engine) as session:
        counts = upsert_structured(session, load_structured(data_copy / "structured"))
        session.commit()
        removed = session.scalar(select(Doctor).where(Doctor.key == "dr-tariq-mehmood"))
        esr = session.scalar(select(LabTest).where(LabTest.code == "LAB-ESR"))

    assert counts["doctors"]["deactivated"] == 1
    assert counts["lab_tests"]["deactivated"] == 1
    assert removed.is_active is False
    assert esr.is_active is False


# --- Slot generation -----------------------------------------------------


def test_planned_slots_follow_the_template_in_local_time() -> None:
    schedule = [
        {"branch": "isb-g10", "days": ["mon", "wed"], "start": "10:00", "end": "11:00", "slot_minutes": 20}
    ]
    planned = planned_slots(
        schedule, first_day=date(2027, 1, 4), days=7, timezone=KARACHI, not_before=NOW
    )

    starts = sorted(start for start, _ in planned)
    assert len(starts) == 6  # 3 slots on Monday + 3 on Wednesday
    # 10:00 Karachi (UTC+5) is 05:00 UTC.
    assert starts[0] == datetime(2027, 1, 4, 5, 0, tzinfo=UTC)
    assert set(planned.values()) == {"isb-g10"}


def _load_catalog(session: Session) -> None:
    upsert_structured(session, load_structured(DATA_DIR / "structured"))
    session.flush()


def _book(session: Session, slot: AvailabilitySlot) -> None:
    user = User(
        email=f"{uuid4().hex}@example.com",
        password_hash="x",
        role=UserRole.PATIENT,
    )
    session.add(user)
    session.flush()
    session.add(PatientProfile(user_id=user.id, full_name="Test Patient"))
    session.add(
        Appointment(
            patient_id=user.id,
            availability_slot_id=slot.id,
            status=AppointmentStatus.CONFIRMED,
        )
    )
    session.flush()


def test_sync_slots_creates_then_is_idempotent(engine) -> None:
    with Session(engine) as session:
        _load_catalog(session)
        first = sync_slots(session, weeks=1, timezone=KARACHI, now=NOW)
        second = sync_slots(session, weeks=1, timezone=KARACHI, now=NOW)
        g10 = session.scalar(select(Branch).where(Branch.key == "isb-g10"))
        tariq = session.scalar(select(Doctor).where(Doctor.key == "dr-tariq-mehmood"))
        tariq_slots = session.scalars(
            select(AvailabilitySlot).where(AvailabilitySlot.doctor_id == tariq.id)
        ).all()

    assert first["created"] > 0
    assert second["created"] == 0 and second["deleted"] == 0
    assert second["unchanged"] == first["created"]
    # Tue + Thu, 10:00-13:00, 30-minute slots, all at G-10.
    assert len(tariq_slots) == 12
    assert {slot.branch_id for slot in tariq_slots} == {g10.id}


def test_schedule_change_keeps_booked_slots_and_never_overlaps_them(engine) -> None:
    with Session(engine) as session:
        _load_catalog(session)
        sync_slots(session, weeks=1, timezone=KARACHI, now=NOW)
        tariq = session.scalar(select(Doctor).where(Doctor.key == "dr-tariq-mehmood"))
        booked = session.scalars(
            select(AvailabilitySlot)
            .where(AvailabilitySlot.doctor_id == tariq.id)
            .order_by(AvailabilitySlot.starts_at)
        ).first()
        _book(session, booked)

        # 30-minute slots become 45-minute slots.
        tariq.schedule = [{**tariq.schedule[0], "slot_minutes": 45}]
        counts = sync_slots(session, weeks=1, timezone=KARACHI, now=NOW)
        remaining = session.scalars(
            select(AvailabilitySlot)
            .where(AvailabilitySlot.doctor_id == tariq.id)
            .order_by(AvailabilitySlot.starts_at)
        ).all()

    assert counts["kept_with_appointments"] == 1
    assert booked.id in {slot.id for slot in remaining}
    for first, second in zip(remaining, remaining[1:]):
        assert first.ends_at <= second.starts_at, "slots overlap"


def test_deactivated_doctor_loses_only_free_future_slots(engine) -> None:
    with Session(engine) as session:
        _load_catalog(session)
        sync_slots(session, weeks=1, timezone=KARACHI, now=NOW)
        tariq = session.scalar(select(Doctor).where(Doctor.key == "dr-tariq-mehmood"))
        booked = session.scalars(
            select(AvailabilitySlot).where(AvailabilitySlot.doctor_id == tariq.id)
        ).first()
        _book(session, booked)
        tariq.is_active = False
        sync_slots(session, weeks=1, timezone=KARACHI, now=NOW)
        remaining = session.scalars(
            select(AvailabilitySlot.id).where(AvailabilitySlot.doctor_id == tariq.id)
        ).all()

    assert remaining == [booked.id]


def test_doctors_without_a_key_are_left_alone(engine) -> None:
    with Session(engine) as session:
        manual = Doctor(display_name="Dr Manual", specialty="Cardiology")
        session.add(manual)
        session.flush()
        slot_start = NOW + timedelta(days=1)
        session.add(
            AvailabilitySlot(
                doctor_id=manual.id, starts_at=slot_start, ends_at=slot_start + timedelta(minutes=30)
            )
        )
        session.flush()
        sync_slots(session, weeks=1, timezone=KARACHI, now=NOW)
        count = session.scalar(
            select(func.count()).select_from(AvailabilitySlot).where(AvailabilitySlot.doctor_id == manual.id)
        )

    assert count == 1


# --- Knowledge sync ------------------------------------------------------


def _chunks(directory: Path):
    return [
        chunk
        for document in load_knowledge_documents(directory)
        for chunk in chunk_document(document, approximate_token_count)
    ]


def test_knowledge_sync_embeds_only_what_changed(engine, data_copy: Path) -> None:
    embedder = FakeEmbedder()
    knowledge = data_copy / "knowledge"
    with Session(engine) as session:
        first = sync_knowledge(session, _chunks(knowledge), embedder)
        session.commit()
        embedded_first = len(embedder.embedded)
        second = sync_knowledge(session, _chunks(knowledge), embedder)
        session.commit()

    assert first["embedded"] == embedded_first > 100
    assert second["embedded"] == 0 and second["unchanged"] == embedded_first

    # Metadata-only change: no re-embedding, but the row is updated.
    visiting = knowledge / "policies" / "visiting_hours.md"
    visiting.write_text(
        visiting.read_text(encoding="utf-8").replace("last_reviewed: 2026-12-01", "last_reviewed: 2027-01-01"),
        encoding="utf-8",
    )
    # A removed document is deleted.
    (knowledge / "policies" / "insurance.md").unlink()
    with Session(engine) as session:
        third = sync_knowledge(session, _chunks(knowledge), embedder)
        session.commit()
        insurance_left = session.scalar(
            select(func.count()).select_from(KnowledgeChunk).where(KnowledgeChunk.doc_id == "policy-insurance")
        )
        visiting_row = session.scalar(
            select(KnowledgeChunk).where(KnowledgeChunk.doc_id == "policy-visiting")
        )

    assert third["embedded"] == 0
    assert third["metadata_updated"] >= 1
    assert third["deleted"] >= 1 and insurance_left == 0
    assert visiting_row.metadata_json["last_reviewed"] == "2027-01-01"
    assert visiting_row.branches == "|isb-g10|rwp-saddar|"


# --- Full run ------------------------------------------------------------


def test_run_ingest_records_a_successful_job(engine, monkeypatch) -> None:
    monkeypatch.setattr("doctorly.agents.tools.clear_catalog_cache", lambda: None)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    summary = runner.run_ingest(
        DATA_DIR,
        session_factory=factory,
        embedder=FakeEmbedder(),
        timezone=KARACHI,
        weeks=1,
        now=NOW,
    )
    with factory() as session:
        job = session.scalars(select(IngestionJob)).one()

    assert job.status == IngestionJobStatus.SUCCEEDED
    assert job.details["doctors"]["created"] == summary["doctors"]["created"] > 0
    assert summary["knowledge"]["embedded"] == summary["knowledge"]["chunks"]


def test_invalid_files_write_nothing(engine, data_copy: Path) -> None:
    _edit_json(
        data_copy / "structured" / "branches.json",
        lambda rows: rows[0].update({"type": "spaceship"}),
    )
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with pytest.raises(DataValidationError):
        runner.run_ingest(
            data_copy,
            session_factory=factory,
            embedder=FakeEmbedder(),
            timezone=KARACHI,
            now=NOW,
        )
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(IngestionJob)) == 0
        assert session.scalar(select(func.count()).select_from(Doctor)) == 0
