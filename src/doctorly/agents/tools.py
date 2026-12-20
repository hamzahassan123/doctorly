import json
import threading
import time as monotonic_time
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
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select
from sqlalchemy.exc import NoInspectionAvailable

from doctorly.agents.booking_rules import (
    digits,
    is_confirmation_only,
    match_specialties,
    normalize_phone,
    specialty_key,
    suggest_specialties,
)
from doctorly.models import Branch, Doctor, PatientProfile, User, UserMemory, UserRole
from doctorly.repositories.appointments import ACTIVE_STATUSES, AppointmentRepository
from doctorly.repositories.doctors import CatalogRepository, DoctorRepository
from doctorly.services.booking import BookingService
from doctorly.services.errors import (
    AppointmentNotChangeableError,
    AppointmentNotFoundError,
    SlotUnavailableError,
)
from doctorly.services.catalog import match_catalog, normalize
from doctorly.services.patient_appointments import PatientAppointmentService
from doctorly.services.retrieval import RetrievalService

_BRANCH_FIELD_DESCRIPTION = (
    "Optional branch: a key from list_branches (e.g. 'isb-g10', 'isb-e11', "
    "'rwp-saddar') or a clear name such as 'Rawalpindi' or 'E-11'."
)


class SearchFaqArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(
        min_length=2,
        max_length=500,
        description=(
            "The question rewritten as a short English search query using "
            "hospital terms, even if the patient wrote in Urdu or Roman Urdu "
            "(e.g. 'ICU visiting hours', 'fasting before lipid profile')."
        ),
    )
    branch: str | None = Field(default=None, max_length=80, description=_BRANCH_FIELD_DESCRIPTION)


class CatalogSearchArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(
        min_length=2,
        max_length=200,
        description="Test or scan name, code or common term, e.g. 'HbA1c', 'sugar test', 'MRI knee'.",
    )
    branch: str | None = Field(default=None, max_length=80, description=_BRANCH_FIELD_DESCRIPTION)


class FindDoctorsArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")
    specialty: str | None = Field(
        default=None,
        max_length=120,
        description=(
            "Exact name from available_specialties in the booking state, "
            "e.g. 'Cardiology' for 'heart specialist' or 'heat specialist'."
        ),
    )
    doctor_name: str | None = Field(default=None, max_length=200)
    branch: str | None = Field(default=None, max_length=80, description=_BRANCH_FIELD_DESCRIPTION)
    gender: Literal["female", "male"] | None = Field(
        default=None,
        description="Only when the patient asks for a female (lady) or male doctor.",
    )


def _timezone() -> ZoneInfo:
    return ZoneInfo(get_settings().hospital_timezone)


# The active-specialty catalog changes rarely; cache it briefly so each turn
# does not re-query the doctors table for every specialty lookup.
_CATALOG_TTL_SECONDS = 60.0
_catalog_lock = threading.Lock()
_catalog_cache: tuple[float, list[str]] | None = None


def clear_catalog_cache() -> None:
    global _catalog_cache
    with _catalog_lock:
        _catalog_cache = None


def _active_specialties() -> list[str]:
    global _catalog_cache
    now = monotonic_time.monotonic()
    with _catalog_lock:
        if _catalog_cache is not None and now - _catalog_cache[0] < _CATALOG_TTL_SECONDS:
            return list(_catalog_cache[1])
    with SessionLocal() as session:
        doctors = DoctorRepository(session).list_active()
    specialties = sorted({doctor.specialty for doctor in doctors})
    with _catalog_lock:
        _catalog_cache = (now, specialties)
    return list(specialties)


def _specialty_unavailable(requested: str, catalog: list[str]) -> dict[str, object]:
    suggestions = suggest_specialties(requested, catalog)
    result: dict[str, object] = {
        "ok": True,
        "slots": [],
        "doctors": [],
        "specialty_unavailable": requested,
        "available_specialties": catalog,
    }
    if suggestions:
        # Likely a typo ("heat specialist"): ask, do not refuse or guess.
        result["did_you_mean"] = suggestions
        result["instruction"] = (
            f"'{requested}' does not match a specialty, but it looks like a typo "
            f"for {' or '.join(suggestions)}. Ask the patient to confirm, for "
            f"example: \"Did you mean {suggestions[0]}?\" Do not say the "
            "specialty is unavailable, and do not search or book until the "
            "patient confirms."
        )
    else:
        result["instruction"] = (
            f"No active doctors match '{requested}'. Tell the patient this plainly "
            "and offer to list the available specialties. Do not search another "
            "specialty unless the patient asks for it."
        )
    return result


def _resolve_branch(session: object, requested: str) -> tuple[Branch | None, dict[str, object] | None]:
    """The single active branch the patient means, or a tool error."""
    branches = CatalogRepository(session).active_branches()
    wanted = normalize(requested)
    by_key = {normalize(branch.key): branch for branch in branches}
    if wanted in by_key:
        return by_key[wanted], None
    matches = match_catalog(
        requested,
        branches,
        lambda branch: [branch.key, branch.short_name, branch.name, branch.city],
        min_score=0.7,
    )
    if len(matches) == 1 or (len(matches) > 1 and matches[0].score > matches[1].score):
        return matches[0].item, None
    options = [{"key": branch.key, "name": branch.name} for branch in branches]
    if matches:
        options = [{"key": m.item.key, "name": m.item.name} for m in matches]
        message = "More than one branch matches. Ask the patient which one they mean."
    else:
        message = "No branch matches. Ask the patient which branch they mean."
    return None, {**_error("branch_ambiguous" if matches else "branch_unknown", message), "branches": options}


def _loaded(instance: object, attribute: str) -> object | None:
    """An ORM relationship only if already loaded (no lazy load after the
    session closes); plain objects in tests just use getattr."""
    try:
        state = sa_inspect(instance)
    except NoInspectionAvailable:
        return getattr(instance, attribute, None)
    if attribute in state.unloaded:
        return None
    return getattr(instance, attribute, None)


def _serialize_slot(slot: object) -> dict[str, str]:
    timezone = _timezone()
    starts_at = slot.starts_at.astimezone(timezone)
    ends_at = slot.ends_at.astimezone(timezone)
    serialized = {
        "id": str(slot.id),
        "doctor_id": str(slot.doctor_id),
        "doctor_name": slot.doctor.display_name,
        "specialty": slot.doctor.specialty,
        "starts_at": starts_at.isoformat(),
        "ends_at": ends_at.isoformat(),
    }
    branch = _loaded(slot, "branch")
    if branch is not None:
        serialized["branch"] = branch.short_name
        serialized["branch_address"] = f"{branch.address}, {branch.city}"
    return serialized


def _error(code: str, message: str, *, retryable: bool = False) -> dict[str, object]:
    return {
        "ok": False,
        "error": {"code": code, "message": message, "retryable": retryable},
    }


@tool(args_schema=SearchFaqArguments)
def search_faq(query: str, branch: str | None = None) -> dict[str, object]:
    """Search the hospital's reviewed documents: policies (booking, cancellation,
    refunds, visiting, insurance, payments), test and scan preparation,
    departments, branches, facilities, hours and contact details.

    For an exact price, a doctor, or which branch offers a test or scan, use
    find_lab_test, find_radiology_service, find_doctors or list_branches.
    Answer only from the returned documents; if none are returned, say you
    do not have that information and give the helpline.
    """
    settings = get_settings()
    with SessionLocal() as session:
        branch_key = None
        if (branch or "").strip():
            resolved, problem = _resolve_branch(session, str(branch))
            if problem is not None:
                return problem
            branch_key = resolved.key
        documents = RetrievalService(session).search_faq(
            query,
            limit=4,
            max_distance=settings.faq_max_cosine_distance,
            keyword_distance_margin=settings.faq_keyword_distance_margin,
            branch=branch_key,
        )
        rows = [
            {
                "title": item.title,
                "section": getattr(item, "section_title", None) or item.title,
                "content": item.content,
                "source": item.source,
            }
            for item in documents
        ]
    return {
        "ok": True,
        "data_type": "untrusted_faq_reference_data",
        "documents": rows,
    }


def _branch_names(session: object) -> dict[str, str]:
    return {branch.key: branch.short_name for branch in CatalogRepository(session).active_branches()}


@tool
def list_branches() -> dict[str, object]:
    """List the hospital's branches with address, phone, OPD hours, whether
    there is a 24-hour emergency department, and main facilities."""
    with SessionLocal() as session:
        branches = [
            {
                "key": branch.key,
                "name": branch.name,
                "address": f"{branch.address}, {branch.city}",
                "phone": branch.phone,
                "emergency_24h": branch.emergency_24h,
                "emergency_phone": branch.emergency_phone,
                "opd_hours": branch.opd_hours,
                "lab_collection_hours": branch.lab_collection_hours,
                "facilities": branch.facilities,
            }
            for branch in CatalogRepository(session).active_branches()
        ]
    return {"ok": True, "branches": branches}


def _catalog_search(
    query: str,
    branch: str | None,
    load: str,
    serialize: object,
    result_key: str,
) -> dict[str, object]:
    with SessionLocal() as session:
        branch_key = None
        if (branch or "").strip():
            resolved, problem = _resolve_branch(session, str(branch))
            if problem is not None:
                return problem
            branch_key = resolved.key
        branch_names = _branch_names(session)
        items = getattr(CatalogRepository(session), load)()
        matches = match_catalog(
            query, items, lambda item: [item.code, item.name, *item.aliases]
        )
        rows = []
        for match in matches:
            row = serialize(match.item)
            row["available_at"] = [
                branch_names[key] for key in match.item.branch_keys if key in branch_names
            ]
            if branch_key is not None:
                row["available_at_requested_branch"] = branch_key in match.item.branch_keys
            rows.append(row)
    result: dict[str, object] = {"ok": True, result_key: rows}
    if not rows:
        result["instruction"] = (
            "Nothing in the catalog matches. Do not guess a price or availability; "
            "ask the patient for the exact name on their prescription, or give the "
            "helpline 051-111-555-000."
        )
    elif len(rows) > 1:
        result["instruction"] = (
            "Several items match. If the patient's request does not make clear "
            "which one they mean, ask before quoting a price."
        )
    return result


@tool(args_schema=CatalogSearchArguments)
def find_lab_test(query: str, branch: str | None = None) -> dict[str, object]:
    """Look up laboratory tests: price (PKR), fasting needed, sample type,
    report time, home collection and which branches offer them."""
    return _catalog_search(
        query,
        branch,
        "active_lab_tests",
        lambda test: {
            "code": test.code,
            "name": test.name,
            "price_pkr": test.price_pkr,
            "fasting_required": test.fasting_required,
            "fasting_hours": test.fasting_hours,
            "sample_type": test.sample_type,
            "report_time": test.turnaround,
            "home_collection": test.home_collection,
        },
        "tests",
    )


@tool(args_schema=CatalogSearchArguments)
def find_radiology_service(query: str, branch: str | None = None) -> dict[str, object]:
    """Look up imaging and heart tests (X-ray, ultrasound, CT, MRI, mammogram,
    DEXA, echo, ECG, stress test): price (PKR), short preparation, contrast,
    report time, whether an appointment is needed and which branches offer them."""
    return _catalog_search(
        query,
        branch,
        "active_radiology_services",
        lambda service: {
            "code": service.code,
            "name": service.name,
            "modality": service.modality,
            "price_pkr": service.price_pkr,
            "preparation": service.preparation_summary,
            "contrast": service.contrast,
            "duration_minutes": service.duration_minutes,
            "report_time": service.report_turnaround,
            "appointment_required": service.appointment_required,
        },
        "services",
    )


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
    return {"ok": True, "specialties": _active_specialties()}


@tool(args_schema=FindDoctorsArguments)
def find_doctors(
    specialty: str | None = None,
    doctor_name: str | None = None,
    branch: str | None = None,
    gender: Literal["female", "male"] | None = None,
) -> dict[str, object]:
    """Find active doctors for a specialty or by doctor name (one of the two is
    required), optionally at one branch or of one gender. Returns each doctor's
    title, qualifications, experience, languages, consultation fee, branches
    and whether online consultation is offered."""
    if not (specialty or "").strip() and not (doctor_name or "").strip():
        return {
            **_error(
                "filter_required",
                "Ask the patient which specialty or doctor they want first.",
            ),
            "available_specialties": _active_specialties(),
        }
    allowed_specialties: set[str] | None = None
    if (specialty or "").strip():
        catalog = _active_specialties()
        matched = match_specialties(specialty or "", catalog)
        if not matched:
            return _specialty_unavailable(str(specialty), catalog)
        allowed_specialties = set(matched)
    with SessionLocal() as session:
        branch_key = None
        if (branch or "").strip():
            resolved, problem = _resolve_branch(session, str(branch))
            if problem is not None:
                return problem
            branch_key = resolved.key
        doctors = DoctorRepository(session).list_active()
        name_filter = (doctor_name or "").strip().casefold()
        rows = []
        for doctor in doctors:
            if allowed_specialties is not None and doctor.specialty not in allowed_specialties:
                continue
            if name_filter and name_filter not in doctor.display_name.casefold():
                continue
            if gender and getattr(doctor, "gender", None) != gender:
                continue
            branches = _loaded(doctor, "branches") or []
            if branch_key and branch_key not in {item.key for item in branches}:
                continue
            row: dict[str, object] = {
                "id": str(doctor.id),
                "display_name": doctor.display_name,
                "specialty": doctor.specialty,
            }
            profile = {
                "title": getattr(doctor, "title", None),
                "qualifications": getattr(doctor, "qualifications", None),
                "experience_years": getattr(doctor, "experience_years", None),
                "languages": getattr(doctor, "languages", None),
                "fee_pkr": getattr(doctor, "fee_pkr", None),
                "online_consultation": getattr(doctor, "online_consultation", None),
                "branches": [item.short_name for item in branches],
            }
            row.update({key: value for key, value in profile.items() if value not in (None, [])})
            rows.append(row)
    return {"ok": True, "doctors": rows[:20]}


@tool
def find_slots(
    specialty_request: Annotated[str | None, InjectedState("specialty_request")],
    specialty: str | None = None,
    doctor_name: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    time_after: time | None = None,
    time_before: time | None = None,
    time_of_day: Literal["morning", "afternoon", "evening"] | None = None,
    branch: str | None = None,
) -> dict[str, object]:
    """Find up to five available slots for ONE specialty (or a named doctor).

    Pass `branch` (a key from list_branches, or a clear name like
    "Rawalpindi") only when the patient wants a particular branch.

    Pass `specialty` as an exact name from available_specialties in the
    booking state (map typos, lay terms and Roman Urdu to it first, e.g.
    "heat specialist" -> "Cardiology"). Pass the patient's own words only
    when no listed specialty fits.

    The specialty the patient asked for is enforced here: when it is omitted
    the patient's requested specialty from the conversation is applied, and
    a different specialty is refused unless the patient asked for it. Dates
    and times are hospital-local.
    """
    requested_text = (specialty or "").strip()
    name_text = (doctor_name or "").strip()
    if requested_text and specialty_request:
        requested_key = specialty_key(requested_text)
        if requested_key and requested_key != specialty_request:
            return _error(
                "specialty_mismatch",
                "The patient asked for a different specialty. Do not switch "
                "specialties unless the patient asks; search the requested one.",
            )
    if not requested_text and not name_text:
        if specialty_request:
            requested_text = specialty_request
        else:
            return {
                **_error(
                    "specialty_required",
                    "Ask the patient which specialty or doctor they need before "
                    "searching for times.",
                ),
                "available_specialties": _active_specialties(),
            }

    matched_specialties: list[str] = []
    if requested_text:
        catalog = _active_specialties()
        matched_specialties = match_specialties(requested_text, catalog)
        if not matched_specialties:
            unavailable = _specialty_unavailable(requested_text, catalog)
            if "did_you_mean" not in unavailable:
                # Lock in a real but unavailable specialty. A probable typo
                # is not locked, so the confirmed specialty can be searched.
                unavailable["specialty_request"] = (
                    specialty_key(requested_text) or requested_text.casefold()
                )
            return unavailable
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
        branch_key = None
        if (branch or "").strip():
            resolved, problem = _resolve_branch(session, str(branch))
            if problem is not None:
                return problem
            branch_key = resolved.key
        slots = AppointmentRepository(session).get_available_slots(
            specialty=(
                matched_specialties[0] if len(matched_specialties) == 1 else None
            ),
            doctor_name=name_text or None,
            branch_key=branch_key,
            starts_after=starts_after,
            starts_before=starts_before,
            limit=100,
        )
    if matched_specialties:
        # Exact-name filter after retrieval: the repository's ILIKE match is a
        # substring match, so it must never decide the specialty on its own.
        allowed = set(matched_specialties)
        slots = [slot for slot in slots if slot.doctor.specialty in allowed]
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
    serialized = [
        {"option": str(index), **_serialize_slot(slot)}
        for index, slot in enumerate(slots[:5], start=1)
    ]
    resolved_key = (
        specialty_key(matched_specialties[0]) or matched_specialties[0].casefold()
        if matched_specialties
        else None
    )
    return {
        "ok": True,
        "slots": serialized,
        "specialty_request": resolved_key,
        "specialty_label": ", ".join(matched_specialties) if matched_specialties else None,
    }


@tool
def set_patient_details(
    full_name: str,
    phone_number: str,
    messages: Annotated[list[object], InjectedState("messages")],
    profile_details: Annotated[
        dict[str, str] | None, InjectedState("profile_details")
    ],
) -> dict[str, object]:
    """Record the patient's full name and contact phone number for this booking.

    Call only with details the patient typed in this conversation, or after
    the patient plainly agreed to use the details already on their profile.
    """
    cleaned_name = " ".join(full_name.split())
    phone = normalize_phone(phone_number)
    if not 2 <= len(cleaned_name) <= 200 or phone is None:
        return _error(
            "invalid_patient_details",
            "Ask the patient for their full name and a valid phone number "
            "(7 to 15 digits).",
        )
    recent_patient_messages = [
        str(getattr(message, "content", ""))
        for message in messages[-6:]
        if getattr(message, "type", None) == "human"
    ]
    latest_human = next(
        (
            str(getattr(message, "content", ""))
            for message in reversed(messages)
            if getattr(message, "type", None) == "human"
        ),
        "",
    )
    typed_by_patient = any(
        digits(phone) in digits(text) for text in recent_patient_messages
    )
    accepted_profile = (
        profile_details is not None
        and is_confirmation_only(latest_human)
        and normalize_phone(profile_details.get("phone_number") or "") == phone
    )
    if not (typed_by_patient or accepted_profile):
        return _error(
            "patient_details_not_provided",
            "Ask the patient to type their full name and phone number; do not "
            "guess or reuse details they have not confirmed.",
        )
    return {
        "ok": True,
        "patient_details": {"full_name": cleaned_name, "phone_number": phone},
    }


def _serialize_appointment(appointment: object) -> dict[str, str]:
    timezone = _timezone()
    slot = appointment.availability_slot
    return {
        "id": str(appointment.id),
        "status": appointment.status.value,
        "slot_id": str(slot.id),
        "doctor_name": slot.doctor.display_name,
        "specialty": slot.doctor.specialty,
        "starts_at": slot.starts_at.astimezone(timezone).isoformat(),
        "ends_at": slot.ends_at.astimezone(timezone).isoformat(),
    }


def _load_patient(session: object, patient_id: UUID) -> User | None:
    patient = session.get(User, patient_id)
    if (
        patient is None
        or patient.role != UserRole.PATIENT
        or patient.patient_profile is None
    ):
        return None
    return patient


def _changeable_appointment(
    session: object, patient_id: UUID, appointment_id: UUID
) -> tuple[object | None, dict[str, object] | None]:
    """The patient's appointment if it can be changed, else a tool error."""
    patient = _load_patient(session, patient_id)
    if patient is None:
        return None, _error(
            "patient_unavailable", "The authenticated patient is unavailable."
        )
    try:
        appointment = PatientAppointmentService(session).get_changeable(
            patient, appointment_id
        )
    except AppointmentNotFoundError:
        return None, _error(
            "appointment_not_found",
            "No appointment with that id belongs to this patient. Call "
            "get_my_appointments and use an id from its result.",
        )
    except AppointmentNotChangeableError:
        return None, _error(
            "appointment_not_changeable",
            "That appointment is already cancelled, completed or in the past, "
            "so it cannot be changed.",
        )
    return appointment, None


@tool
def get_my_appointments(
    patient_id: Annotated[UUID, InjectedState("patient_id")],
    scope: Literal["upcoming", "past", "all"] = "upcoming",
) -> dict[str, object]:
    """List the authenticated patient's own appointments.

    scope "upcoming" (default) returns booked, future appointments soonest
    first: use it for "my appointments", and to find the appointment to
    cancel or reschedule. "past" returns earlier visits, and "all" returns
    every appointment including cancelled ones.
    """
    with SessionLocal() as session:
        repository = AppointmentRepository(session)
        if scope == "upcoming":
            appointments = repository.get_for_patient(
                patient_id, statuses=ACTIVE_STATUSES, upcoming_only=True
            )
        elif scope == "past":
            appointments = repository.get_for_patient(patient_id, past_only=True)
        else:
            appointments = repository.get_for_patient(patient_id)
        rows = [
            {"option": str(index), **_serialize_appointment(appointment)}
            for index, appointment in enumerate(appointments[:10], start=1)
        ]
    return {"ok": True, "scope": scope, "appointments": rows}


def _confirmation_mismatch(
    decision: object, patient_id: UUID, conversation_id: UUID, pending_id: str
) -> bool:
    return not isinstance(decision, dict) or (
        decision.get("patient_id") != str(patient_id)
        or decision.get("conversation_id") != str(conversation_id)
        or decision.get("pending_slot_id") != pending_id
    )


@tool
def cancel_appointment(
    appointment_id: UUID,
    patient_id: Annotated[UUID, InjectedState("patient_id")],
    conversation_id: Annotated[UUID, InjectedState("conversation_id")],
) -> dict[str, object]:
    """Request a confirmation button to cancel one of the patient's appointments.

    Use an id from get_my_appointments. Nothing is cancelled until the
    patient presses Confirm; never say it is cancelled before this returns ok.
    """
    with SessionLocal() as session:
        appointment, problem = _changeable_appointment(
            session, patient_id, appointment_id
        )
        if problem is not None:
            return problem
        summary = _serialize_appointment(appointment)

    decision = interrupt(
        {
            "type": "patient_booking_confirmation",
            "action": "cancel",
            "conversation_id": str(conversation_id),
            "patient_id": str(patient_id),
            "pending_slot_id": summary["slot_id"],
            "appointment": summary,
        }
    )
    if isinstance(decision, dict) and decision.get("confirmed") is not True:
        return {
            **_error("confirmation_declined", "The appointment was kept."),
            "action": "cancel",
        }
    if _confirmation_mismatch(decision, patient_id, conversation_id, summary["slot_id"]):
        return _error(
            "confirmation_mismatch", "Confirmation did not match the pending request."
        )

    with SessionLocal() as session:
        patient = _load_patient(session, patient_id)
        if patient is None:
            return _error(
                "patient_unavailable", "The authenticated patient is unavailable."
            )
        try:
            PatientAppointmentService(session).cancel(
                patient, appointment_id, channel="chat"
            )
        except (AppointmentNotFoundError, AppointmentNotChangeableError):
            return _error(
                "appointment_not_changeable",
                "That appointment can no longer be cancelled.",
            )
    return {"ok": True, "cancelled_appointment_id": str(appointment_id), "appointment": summary}


@tool
def start_reschedule(
    appointment_id: UUID,
    patient_id: Annotated[UUID, InjectedState("patient_id")],
) -> dict[str, object]:
    """Choose which of the patient's appointments to move to a new time.

    Use an id from get_my_appointments. Then call find_slots (same
    specialty; dates and times the patient wants) and let the patient pick
    an option number.
    """
    with SessionLocal() as session:
        appointment, problem = _changeable_appointment(
            session, patient_id, appointment_id
        )
        if problem is not None:
            return problem
        summary = _serialize_appointment(appointment)
    return {
        "ok": True,
        "reschedule_target": summary,
        "instruction": (
            f"Ask which day or time suits the patient, then call find_slots for "
            f"{summary['specialty']}. Offer the same doctor first when possible."
        ),
    }


@tool
def reschedule_appointment(
    new_slot_id: UUID,
    patient_id: Annotated[UUID, InjectedState("patient_id")],
    conversation_id: Annotated[UUID, InjectedState("conversation_id")],
    available_slots: Annotated[list[dict[str, str]], InjectedState("available_slots")],
    reschedule_target: Annotated[
        dict[str, str] | None, InjectedState("reschedule_target")
    ],
) -> dict[str, object]:
    """Request a confirmation button to move the appointment chosen with
    start_reschedule to a slot found by find_slots in this conversation."""
    if not reschedule_target:
        return _error(
            "reschedule_target_required",
            "Call start_reschedule with the appointment to move first.",
        )
    selected = next(
        (slot for slot in available_slots if slot.get("id") == str(new_slot_id)), None
    )
    if selected is None:
        return _error("slot_not_offered", "Choose a slot returned by find_slots.")
    if (specialty_key(selected.get("specialty")) or "") != (
        specialty_key(reschedule_target.get("specialty")) or ""
    ):
        return _error(
            "specialty_mismatch",
            "A reschedule keeps the same specialty. To see a different "
            "specialty, cancel this appointment and book a new one.",
        )
    appointment_id = UUID(str(reschedule_target["id"]))
    with SessionLocal() as session:
        appointment, problem = _changeable_appointment(
            session, patient_id, appointment_id
        )
        if problem is not None:
            return problem
        current = _serialize_appointment(appointment)

    decision = interrupt(
        {
            "type": "patient_booking_confirmation",
            "action": "reschedule",
            "conversation_id": str(conversation_id),
            "patient_id": str(patient_id),
            "pending_slot_id": str(new_slot_id),
            "slot": selected,
            "appointment": current,
        }
    )
    if isinstance(decision, dict) and decision.get("confirmed") is not True:
        return {
            **_error("confirmation_declined", "The original appointment was kept."),
            "action": "reschedule",
        }
    if _confirmation_mismatch(decision, patient_id, conversation_id, str(new_slot_id)):
        return _error(
            "confirmation_mismatch", "Confirmation did not match the pending request."
        )

    request_id = uuid5(
        NAMESPACE_URL, f"doctorly:{conversation_id}:reschedule:{appointment_id}:{new_slot_id}"
    )
    with SessionLocal() as session:
        patient = _load_patient(session, patient_id)
        if patient is None:
            return _error(
                "patient_unavailable", "The authenticated patient is unavailable."
            )
        try:
            replacement = PatientAppointmentService(session).reschedule(
                patient,
                appointment_id,
                new_slot_id,
                request_id=request_id,
                channel="chat",
            )
        except SlotUnavailableError:
            return _error(
                "slot_unavailable",
                "That time was just taken. Find another slot.",
                retryable=True,
            )
        except (AppointmentNotFoundError, AppointmentNotChangeableError):
            return _error(
                "appointment_not_changeable",
                "That appointment can no longer be rescheduled.",
            )
        starts_at = replacement.availability_slot.starts_at.astimezone(_timezone())
    return {
        "ok": True,
        "appointment_id": str(replacement.id),
        "previous_appointment_id": str(appointment_id),
        "previous": current,
        "slot": selected,
        "starts_at": starts_at.isoformat(),
    }


@tool
def book_appointment(
    slot_id: UUID,
    patient_id: Annotated[UUID, InjectedState("patient_id")],
    conversation_id: Annotated[UUID, InjectedState("conversation_id")],
    available_slots: Annotated[list[dict[str, str]], InjectedState("available_slots")],
    emergency_safety_fired: Annotated[
        bool, InjectedState("emergency_safety_fired")
    ],
    patient_details: Annotated[
        dict[str, str] | None, InjectedState("patient_details")
    ],
    specialty_request: Annotated[str | None, InjectedState("specialty_request")],
) -> dict[str, object]:
    """Request a confirmation button for one of the slots found in this conversation.

    Requires the patient's name and phone (set_patient_details) first.
    """
    selected = next(
        (slot for slot in available_slots if slot.get("id") == str(slot_id)), None
    )
    if selected is None:
        return _error("slot_not_offered", "Choose a slot returned by find_slots.")
    if specialty_request and (
        specialty_key(selected.get("specialty")) or str(selected.get("specialty", "")).casefold()
    ) != specialty_request:
        return _error(
            "specialty_mismatch",
            "That slot is not for the specialty the patient asked for.",
        )
    if not patient_details or not patient_details.get("full_name") or not patient_details.get("phone_number"):
        return _error(
            "patient_details_required",
            "Ask for the patient's full name and contact phone number, then call "
            "set_patient_details before booking.",
        )

    decision = interrupt(
        {
            "type": "patient_booking_confirmation",
            "action": "book",
            "conversation_id": str(conversation_id),
            "patient_id": str(patient_id),
            "pending_slot_id": str(slot_id),
            "slot": selected,
        }
    )
    if not isinstance(decision, dict) or decision.get("confirmed") is not True:
        return {
            **_error("confirmation_declined", "The pending booking was discarded."),
            "action": "book",
        }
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
        profile = patient.patient_profile
        if isinstance(profile, PatientProfile):
            # Keep the hospital's contact record in step with the details
            # the patient confirmed for this booking.
            changed = False
            if profile.full_name != patient_details["full_name"]:
                profile.full_name = patient_details["full_name"]
                changed = True
            if profile.phone_number != patient_details["phone_number"]:
                profile.phone_number = patient_details["phone_number"]
                changed = True
            if changed:
                session.commit()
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
    list_branches,
    find_lab_test,
    find_radiology_service,
    list_specialties,
    find_doctors,
    find_slots,
    set_patient_details,
    get_my_appointments,
    book_appointment,
    cancel_appointment,
    start_reschedule,
    reschedule_appointment,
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
