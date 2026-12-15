import json
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, UUID, uuid5
from zoneinfo import ZoneInfo

from langchain_core.tools import tool
from langgraph.prebuilt import InjectedState
from langgraph.types import interrupt
from pydantic import BaseModel, ConfigDict, Field
from doctorly.core.config import get_settings
from doctorly.db.session import SessionLocal
from sqlalchemy import select

from doctorly.models import Doctor, User, UserMemory, UserRole
from doctorly.repositories.appointments import AppointmentRepository
from doctorly.repositories.doctors import DoctorRepository
from doctorly.services.booking import BookingService
from doctorly.services.errors import SlotUnavailableError
from doctorly.services.retrieval import RetrievalService


class SearchFaqArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=2, max_length=500)


class FindDoctorsArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")
    specialty: str | None = Field(default=None, max_length=120)
    doctor_name: str | None = Field(default=None, max_length=200)


class FindSlotsArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")
    specialty: str | None = Field(default=None, max_length=120)
    doctor_name: str | None = Field(default=None, max_length=200)
    start_date: date | None = None
    end_date: date | None = None
    time_after: time | None = None
    time_before: time | None = None
    time_of_day: Literal["morning", "afternoon", "evening"] | None = None


def _timezone() -> ZoneInfo:
    return ZoneInfo(get_settings().hospital_timezone)


def _serialize_slot(slot: object) -> dict[str, str]:
    timezone = _timezone()
    starts_at = slot.starts_at.astimezone(timezone)
    ends_at = slot.ends_at.astimezone(timezone)
    return {
        "id": str(slot.id),
        "doctor_id": str(slot.doctor_id),
        "doctor_name": slot.doctor.display_name,
        "specialty": slot.doctor.specialty,
        "starts_at": starts_at.isoformat(),
        "ends_at": ends_at.isoformat(),
    }


def _error(code: str, message: str, *, retryable: bool = False) -> dict[str, object]:
    return {
        "ok": False,
        "error": {"code": code, "message": message, "retryable": retryable},
    }


@tool(args_schema=SearchFaqArguments)
def search_faq(query: str) -> dict[str, object]:
    """Search reviewed hospital FAQ content for a patient question."""
    settings = get_settings()
    with SessionLocal() as session:
        documents = RetrievalService(session).search_faq(
            query,
            limit=3,
            max_distance=settings.faq_max_cosine_distance,
        )
    return {
        "ok": True,
        "data_type": "untrusted_faq_reference_data",
        "documents": [
            {"title": item.title, "content": item.content, "source": item.source}
            for item in documents
        ],
    }


def normalize_preference_consent(reply: object) -> str:
    text = str(reply).strip().lower().rstrip(".!?")
    return text if text in {"yes", "yes please", "ok", "okay", "haan"} else ""


def _get_memories(session: object, patient_id: UUID) -> dict[str, str]:
    rows = session.scalars(
        select(UserMemory).where(UserMemory.patient_id == patient_id)
    ).all()
    return {row.key: row.value for row in rows}


def _validate_preference(session: object, key: str, value: str) -> str | None:
    cleaned = value.strip()
    if key == "preferred_time_of_day":
        allowed = {"morning", "afternoon", "evening"}
        return cleaned if cleaned.casefold() in allowed else None
    if key == "preferred_language":
        allowed = {"english", "urdu", "roman urdu"}
        return cleaned if cleaned.casefold() in allowed else None
    if key == "preferred_doctor":
        for doctor in session.scalars(
            select(Doctor).where(Doctor.is_active.is_(True))
        ).all():
            if cleaned.casefold() == doctor.display_name.strip().casefold():
                return doctor.display_name
    return None


@tool
def get_my_preferences(
    patient_id: Annotated[UUID, InjectedState("patient_id")],
) -> dict[str, object]:
    """List the authenticated patient's saved preferences."""
    with SessionLocal() as session:
        return {"ok": True, "preferences": _get_memories(session, patient_id)}


@tool
def save_preference(
    key: Literal["preferred_doctor", "preferred_time_of_day", "preferred_language"],
    value: str,
    patient_id: Annotated[UUID, InjectedState("patient_id")],
    pending_preference: Annotated[dict[str, str] | None, InjectedState("pending_preference")],
    messages: Annotated[list[object], InjectedState("messages")],
) -> dict[str, object]:
    """Save a preference only after the patient plainly replies yes to the consent prompt."""
    with SessionLocal() as session:
        validated = _validate_preference(session, key, value)
        if validated is None:
            return _error("invalid_preference", "That preference value is not allowed.")

        latest_human = ""
        for message in reversed(messages):
            if getattr(message, "type", None) == "human":
                latest_human = str(getattr(message, "content", "")).strip()
                break
        consented = (
            normalize_preference_consent(latest_human) != ""
            and pending_preference is not None
            and pending_preference.get("key") == key
            and pending_preference.get("value") == validated
        )
        if not consented:
            return {
                "ok": True,
                "consent_required": True,
                "pending_preference": {"key": key, "value": validated},
            }

        existing = session.scalar(
            select(UserMemory).where(
                UserMemory.patient_id == patient_id,
                UserMemory.key == key,
            )
        )
        if existing is None:
            session.add(UserMemory(patient_id=patient_id, key=key, value=validated))
        else:
            existing.value = validated
        session.commit()
        return {"ok": True, "saved": True, "key": key, "value": validated}


@tool
def list_specialties() -> dict[str, object]:
    """List specialties with active doctors."""
    with SessionLocal() as session:
        doctors = DoctorRepository(session).list_active()
    return {"ok": True, "specialties": sorted({doctor.specialty for doctor in doctors})}


@tool(args_schema=FindDoctorsArguments)
def find_doctors(
    specialty: str | None = None,
    doctor_name: str | None = None,
) -> dict[str, object]:
    """Find active doctors, optionally filtered by specialty or name."""
    with SessionLocal() as session:
        doctors = DoctorRepository(session).list_active()
    specialty_filter = (specialty or "").strip().casefold()
    name_filter = (doctor_name or "").strip().casefold()
    matches = [
        doctor
        for doctor in doctors
        if (not specialty_filter or specialty_filter in doctor.specialty.casefold())
        and (not name_filter or name_filter in doctor.display_name.casefold())
    ]
    return {
        "ok": True,
        "doctors": [
            {
                "id": str(doctor.id),
                "display_name": doctor.display_name,
                "specialty": doctor.specialty,
            }
            for doctor in matches[:20]
        ],
    }


@tool(args_schema=FindSlotsArguments)
def find_slots(
    specialty: str | None = None,
    doctor_name: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    time_after: time | None = None,
    time_before: time | None = None,
    time_of_day: Literal["morning", "afternoon", "evening"] | None = None,
) -> dict[str, object]:
    """Find up to five available appointment slots using hospital-local dates and times."""
    timezone = _timezone()
    starts_after = (
        datetime.combine(start_date, time.min, tzinfo=timezone).astimezone(UTC)
        if start_date
        else None
    )
    last_date = end_date or start_date
    starts_before = (
        datetime.combine(
            last_date + timedelta(days=1), time.min, tzinfo=timezone
        ).astimezone(UTC)
        if last_date
        else None
    )
    with SessionLocal() as session:
        slots = AppointmentRepository(session).get_available_slots(
            specialty=specialty,
            doctor_name=doctor_name,
            starts_after=starts_after,
            starts_before=starts_before,
            limit=100,
        )
    if time_of_day:
        hour_ranges = {
            "morning": range(6, 12),
            "afternoon": range(12, 17),
            "evening": range(17, 23),
        }
        slots = [
            slot
            for slot in slots
            if timezone
            and slot.starts_at.astimezone(timezone).hour in hour_ranges[time_of_day]
        ]
    if time_after:
        earliest = time_after.replace(tzinfo=None)
        slots = [
            slot
            for slot in slots
            if slot.starts_at.astimezone(timezone).time().replace(tzinfo=None)
            >= earliest
        ]
    if time_before:
        latest = time_before.replace(tzinfo=None)
        slots = [
            slot
            for slot in slots
            if slot.starts_at.astimezone(timezone).time().replace(tzinfo=None) <= latest
        ]
    return {"ok": True, "slots": [_serialize_slot(slot) for slot in slots[:5]]}


@tool
def get_my_appointments(
    patient_id: Annotated[UUID, InjectedState("patient_id")],
) -> dict[str, object]:
    """List appointments belonging only to the authenticated patient."""
    timezone = _timezone()
    with SessionLocal() as session:
        appointments = AppointmentRepository(session).get_for_patient(patient_id)
        rows = [
            {
                "id": str(appointment.id),
                "status": appointment.status.value,
                "doctor_name": appointment.availability_slot.doctor.display_name,
                "specialty": appointment.availability_slot.doctor.specialty,
                "starts_at": appointment.availability_slot.starts_at.astimezone(
                    timezone
                ).isoformat(),
            }
            for appointment in appointments[:20]
        ]
    return {"ok": True, "appointments": rows}


@tool
def book_appointment(
    slot_id: UUID,
    patient_id: Annotated[UUID, InjectedState("patient_id")],
    conversation_id: Annotated[UUID, InjectedState("conversation_id")],
    available_slots: Annotated[list[dict[str, str]], InjectedState("available_slots")],
    emergency_safety_fired: Annotated[
        bool, InjectedState("emergency_safety_fired")
    ],
) -> dict[str, object]:
    """Request a confirmation button for one of the slots found in this conversation."""
    selected = next(
        (slot for slot in available_slots if slot.get("id") == str(slot_id)), None
    )
    if selected is None:
        return _error("slot_not_offered", "Choose a slot returned by find_slots.")

    decision = interrupt(
        {
            "type": "patient_booking_confirmation",
            "conversation_id": str(conversation_id),
            "patient_id": str(patient_id),
            "pending_slot_id": str(slot_id),
            "slot": selected,
        }
    )
    if not isinstance(decision, dict) or decision.get("confirmed") is not True:
        return _error("confirmation_declined", "The pending booking was discarded.")
    if (
        decision.get("patient_id") != str(patient_id)
        or decision.get("conversation_id") != str(conversation_id)
        or decision.get("pending_slot_id") != str(slot_id)
    ):
        return _error(
            "confirmation_mismatch", "Confirmation did not match the pending booking."
        )

    booking_request_id = uuid5(NAMESPACE_URL, f"doctorly:{conversation_id}:{slot_id}")
    with SessionLocal() as session:
        patient = session.get(User, patient_id)
        if (
            patient is None
            or patient.role != UserRole.PATIENT
            or patient.patient_profile is None
        ):
            return _error(
                "patient_unavailable", "The authenticated patient is unavailable."
            )
        try:
            appointment = BookingService(session).book(
                patient,
                slot_id,
                booking_request_id=booking_request_id,
                emergency_safety_fired=emergency_safety_fired,
            )
        except SlotUnavailableError:
            return _error(
                "slot_unavailable",
                "That slot is no longer available. Find another slot.",
                retryable=True,
            )
        timezone = _timezone()
        starts_at = appointment.availability_slot.starts_at.astimezone(timezone)
    return {
        "ok": True,
        "appointment_id": str(appointment.id),
        "slot": selected,
        "starts_at": starts_at.isoformat(),
    }


TOOLS = [
    get_my_preferences,
    save_preference,
    search_faq,
    list_specialties,
    find_doctors,
    find_slots,
    get_my_appointments,
    book_appointment,
]


def structured_tool_error(error: Exception) -> str:
    return json.dumps(
        {
            "ok": False,
            "error": {
                "code": "invalid_arguments",
                "message": "Tool arguments did not pass validation. Correct them to match the tool schema.",
                "retryable": True,
            },
        }
    )
