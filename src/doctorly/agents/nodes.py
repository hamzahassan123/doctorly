from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
import re
from typing import Protocol
from uuid import NAMESPACE_URL, UUID, uuid5
from zoneinfo import ZoneInfo

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langgraph.types import interrupt
from sqlalchemy.orm import Session

from doctorly.agents.safety import emergency_response, mentions_symptom_or_pain
from doctorly.agents.state import AgentState
from doctorly.core.config import get_settings
from doctorly.core.llm import get_llm
from doctorly.db.session import SessionLocal
from doctorly.models import User
from doctorly.repositories.appointments import AppointmentRepository
from doctorly.repositories.doctors import DoctorRepository
from doctorly.schemas.agent import BookingPreferences, RouteDecision
from doctorly.services.booking import BookingService
from doctorly.services.errors import SlotUnavailableError
from doctorly.services.llm_reliability import invoke_with_retry
from doctorly.services.retrieval import RetrievalService

NO_FAQ_INFORMATION = "I don't have this information, please call the helpline."
CLARIFYING_RESPONSE = "Could you please rephrase your question?"
CONFIRMATION_PROMPT = (
    "Please review this appointment and reply “confirm booking” if you want me "
    "to book it. Nothing will be booked until you confirm."
)


class StructuredRouter(Protocol):
    def invoke(self, messages: list[BaseMessage]) -> RouteDecision: ...


class StructuredBookingParser(Protocol):
    def invoke(self, messages: list[BaseMessage]) -> BookingPreferences: ...


def _last_user_text(state: AgentState) -> str:
    for message in reversed(state["messages"]):
        if isinstance(message, HumanMessage):
            if isinstance(message.content, str):
                return message.content
            return str(message.content)
    raise ValueError("Agent state must include a human message")


def _router_model() -> StructuredRouter:
    return get_llm().with_structured_output(RouteDecision)


def _route_system_prompt() -> str:
    return (
        "Classify the latest patient message into exactly one intent: faq for "
        "hospital policy or general hospital information, booking for finding "
        "or selecting an appointment, emergency for possible immediate danger, "
        "or clarifying when the request is unclear. Never diagnose or provide "
        "medical advice. When symptoms could indicate urgent danger, prefer "
        "emergency. Return a confidence from 0 to 1."
    )


def emergency_node(state: AgentState) -> dict[str, object]:
    response = emergency_response(state.get("emergency_category"))
    message = AIMessage(content=response)
    return {
        "messages": [message],
        "intent": "emergency",
        "emergency_category": state.get("emergency_category") or "general",
        "response": response,
        "retrieved_context": [],
        "available_slots": [],
    }


def router_node(
    state: AgentState,
    router_model: StructuredRouter | None = None,
) -> dict[str, object]:
    text = _last_user_text(state)
    decision = invoke_with_retry(
        lambda: (router_model or _router_model()).invoke(
            [
                SystemMessage(content=_route_system_prompt()),
                HumanMessage(content=text),
            ]
        )
    )

    intent = decision.intent
    if decision.confidence < 0.6:
        intent = "emergency" if mentions_symptom_or_pain(text) else "clarifying"

    return {"intent": intent}


def clarifying_node(_state: AgentState) -> dict[str, object]:
    return {
        "messages": [AIMessage(content=CLARIFYING_RESPONSE)],
        "intent": "clarifying",
        "response": CLARIFYING_RESPONSE,
        "retrieved_context": [],
        "available_slots": [],
    }


def make_faq_node(
    session_factory: Callable[[], Session] = SessionLocal,
    retrieval_factory: Callable[[Session], RetrievalService] = RetrievalService,
) -> Callable[[AgentState], dict[str, object]]:
    def faq_node(state: AgentState) -> dict[str, object]:
        settings = get_settings()
        with session_factory() as session:
            documents = retrieval_factory(session).search_faq(
                _last_user_text(state),
                limit=3,
                max_distance=settings.faq_max_cosine_distance,
            )

        context = [
            {
                "title": document.title,
                "content": document.content,
                "source": document.source,
            }
            for document in documents
        ]
        if context:
            answer = "\n\n".join(
                f"{item['title']}\n{item['content']}" for item in context
            )
        else:
            answer = NO_FAQ_INFORMATION

        return {
            "messages": [AIMessage(content=answer)],
            "intent": "faq",
            "retrieved_context": context,
            "available_slots": [],
            "response": answer,
        }

    return faq_node


def make_booking_node(
    session_factory: Callable[[], Session] = SessionLocal,
    preferences_model: StructuredBookingParser | None = None,
) -> Callable[[AgentState], dict[str, object]]:
    def booking_node(state: AgentState) -> dict[str, object]:
        latest_text = _last_user_text(state).strip()
        preferences = BookingPreferences.model_validate(
            state.get("booking_preferences", {})
        )

        if _is_cancel(latest_text):
            return _booking_result(
                "I cancelled this booking request. No appointment was created.",
                booking_active=False,
                booking_preferences={},
                booking_slots=[],
                pending_booking_slot={},
                manual_review_required=False,
            )

        selected_slot = state.get("pending_booking_slot")
        if selected_slot and _is_confirmation(latest_text):
            if state.get("manual_review_required", False):
                decision = interrupt(
                    {
                        "type": "appointment_booking",
                        "conversation_id": str(state["conversation_id"]),
                        "slot": selected_slot,
                        "reason": "Patient requested staff review before booking.",
                    }
                )
                if (
                    not isinstance(decision, dict)
                    or decision.get("approved") is not True
                ):
                    return _booking_result(
                        "Staff did not approve this booking request. No appointment "
                        "was created.",
                        booking_active=False,
                        booking_preferences={},
                        booking_slots=[],
                        pending_booking_slot={},
                        manual_review_required=False,
                    )

            patient_id = state["patient_id"]
            conversation_id = state["conversation_id"]
            slot_id = UUID(selected_slot["id"])
            request_id = uuid5(NAMESPACE_URL, f"doctorly:{conversation_id}:{slot_id}")
            with session_factory() as session:
                patient = session.get(User, patient_id)
                if patient is None:
                    raise PermissionError("The authenticated patient is unavailable")
                try:
                    appointment = BookingService(session).book(
                        patient,
                        slot_id,
                        booking_request_id=request_id,
                    )
                except SlotUnavailableError:
                    return _booking_result(
                        "That slot is no longer available. Please choose another "
                        "available option.",
                        booking_active=True,
                        booking_preferences=preferences.model_dump(mode="json"),
                        booking_slots=[],
                        pending_booking_slot={},
                        manual_review_required=False,
                    )
                starts_at = appointment.availability_slot.starts_at.astimezone(UTC)
                response = (
                    "Your appointment is confirmed with "
                    f"{selected_slot['doctor_name']} ({selected_slot['specialty']}) "
                    f"at {starts_at.isoformat()}."
                )
            return _booking_result(
                response,
                booking_active=False,
                booking_preferences={},
                booking_slots=[],
                pending_booking_slot={},
                manual_review_required=False,
                appointment_id=str(appointment.id),
            )

        if not selected_slot and state.get("booking_slots"):
            chosen = _choose_slot(latest_text, state["booking_slots"])
            if chosen is not None:
                response = (
                    f"You selected {chosen['doctor_name']} ({chosen['specialty']}) "
                    f"at {chosen['starts_at']}. {CONFIRMATION_PROMPT}"
                )
                return _booking_result(
                    response,
                    booking_active=True,
                    booking_preferences=preferences.model_dump(mode="json"),
                    booking_slots=state["booking_slots"],
                    pending_booking_slot=chosen,
                    manual_review_required=bool(
                        state.get("manual_review_required", False)
                    ),
                    awaiting_confirmation=True,
                )

        if selected_slot:
            chosen = _choose_slot(latest_text, state.get("booking_slots", []))
            if chosen is not None:
                response = (
                    f"You selected {chosen['doctor_name']} ({chosen['specialty']}) "
                    f"at {chosen['starts_at']}. {CONFIRMATION_PROMPT}"
                )
                return _booking_result(
                    response,
                    booking_active=True,
                    booking_preferences=preferences.model_dump(mode="json"),
                    booking_slots=state.get("booking_slots", []),
                    pending_booking_slot=chosen,
                    manual_review_required=bool(
                        state.get("manual_review_required", False)
                    ),
                    awaiting_confirmation=True,
                )
            return _booking_result(
                "Please choose one of the numbered available slots, or say "
                "“cancel booking” to stop.",
                booking_active=True,
                booking_preferences=preferences.model_dump(mode="json"),
                booking_slots=state.get("booking_slots", []),
                pending_booking_slot={},
                manual_review_required=bool(state.get("manual_review_required", False)),
            )

        with session_factory() as session:
            doctors = DoctorRepository(session).list_active()
            specialties = sorted({doctor.specialty for doctor in doctors})
            doctor_names = sorted({doctor.display_name for doctor in doctors})

        if not specialties:
            return _booking_result(
                "There are no doctors available to book right now. Please try again "
                "later or contact the hospital.",
                booking_active=False,
                booking_preferences={},
                booking_slots=[],
                pending_booking_slot={},
                manual_review_required=False,
            )

        parser = preferences_model or get_llm().with_structured_output(
            BookingPreferences
        )
        extracted = invoke_with_retry(
            lambda: parser.invoke(
                [
                    SystemMessage(
                        content=(
                            "Extract appointment preferences from the latest patient "
                            "message. Choose a specialty and doctor only from these "
                            f"active records: {specialties}; {doctor_names}. Return "
                            "ISO calendar dates for a requested range, resolving "
                            "relative dates from "
                            f"{datetime.now(ZoneInfo(get_settings().hospital_timezone)).date().isoformat()} in "
                            f"{get_settings().hospital_timezone}. Use time_of_day "
                            "morning, afternoon, or evening when stated. Set "
                            "needs_staff_review only if the patient explicitly asks "
                            "for staff/manual review before booking. Never invent "
                            "slot IDs or claim a slot is available."
                        )
                    ),
                    HumanMessage(content=latest_text),
                ]
            )
        )
        extracted = BookingPreferences.model_validate(extracted)
        needs_staff_review = bool(
            extracted.needs_staff_review or state.get("manual_review_required", False)
        )
        if extracted.specialty is None and extracted.doctor_name is None:
            return _booking_result(
                "Which doctor or specialty would you like to see?",
                booking_active=True,
                booking_preferences=preferences.model_dump(mode="json"),
                booking_slots=[],
                pending_booking_slot={},
                manual_review_required=needs_staff_review,
            )

        merged = preferences.model_copy(
            update={
                key: value
                for key, value in extracted.model_dump().items()
                if value is not None and key != "needs_staff_review"
            }
        )
        timezone = ZoneInfo(get_settings().hospital_timezone)
        starts_after = (
            datetime.combine(merged.start_date, time.min, tzinfo=timezone).astimezone(
                UTC
            )
            if merged.start_date
            else None
        )
        starts_before = (
            datetime.combine(
                merged.end_date + timedelta(days=1), time.min, tzinfo=timezone
            ).astimezone(UTC)
            if merged.end_date
            else (
                datetime.combine(
                    merged.start_date + timedelta(days=1), time.min, tzinfo=timezone
                ).astimezone(UTC)
                if merged.start_date
                else None
            )
        )
        with session_factory() as session:
            slots = AppointmentRepository(session).get_available_slots(
                specialty=merged.specialty,
                doctor_name=merged.doctor_name,
                starts_after=starts_after,
                starts_before=starts_before,
                limit=500,
            )

        if merged.time_of_day:
            hours = {
                "morning": range(6, 12),
                "afternoon": range(12, 17),
                "evening": range(17, 23),
            }[merged.time_of_day]
            slots = [
                slot
                for slot in slots
                if slot.starts_at.astimezone(timezone).hour in hours
            ]
        available_slots = [
            {
                "id": str(slot.id),
                "doctor_id": str(slot.doctor_id),
                "doctor_name": slot.doctor.display_name,
                "specialty": slot.doctor.specialty,
                "starts_at": slot.starts_at.astimezone(UTC).isoformat(),
                "ends_at": slot.ends_at.astimezone(UTC).isoformat(),
            }
            for slot in slots[:5]
        ]
        if not available_slots:
            response = (
                "I couldn't find an available slot matching those preferences. "
                "Would you like to change the date or time preference?"
            )
        else:
            response = (
                "I found these available slots. Please choose a number:\n"
                + "\n".join(
                    f"{index}. {slot['doctor_name']} ({slot['specialty']}) — "
                    f"{slot['starts_at']}"
                    for index, slot in enumerate(available_slots, start=1)
                )
            )

        return _booking_result(
            response,
            booking_active=True,
            booking_preferences=merged.model_dump(mode="json"),
            booking_slots=available_slots,
            pending_booking_slot={},
            manual_review_required=needs_staff_review,
            available_slots=available_slots,
        )

    return booking_node


def _booking_result(
    response: str,
    *,
    booking_active: bool,
    booking_preferences: dict[str, object],
    booking_slots: list[dict[str, str]],
    pending_booking_slot: dict[str, str],
    manual_review_required: bool,
    available_slots: list[dict[str, str]] | None = None,
    appointment_id: str | None = None,
    awaiting_confirmation: bool = False,
) -> dict[str, object]:
    result: dict[str, object] = {
        "messages": [AIMessage(content=response)],
        "intent": "booking",
        "retrieved_context": [],
        "available_slots": available_slots or [],
        "response": response,
        "booking_active": booking_active,
        "booking_preferences": booking_preferences,
        "booking_slots": booking_slots,
        "pending_booking_slot": pending_booking_slot,
        "manual_review_required": manual_review_required,
        "awaiting_confirmation": awaiting_confirmation,
    }
    if appointment_id is not None:
        result["appointment_id"] = appointment_id
    return result


def _is_confirmation(text: str) -> bool:
    return bool(
        re.fullmatch(
            r"(?:yes(?:,?\s+please)?|confirm(?:\s+booking)?|"
            r"yes,?\s+confirm(?:\s+booking)?|book it|i confirm|"
            r"yes,?\s+i confirm)",
            text.strip().lower().rstrip(".!?"),
        )
    )


def _is_cancel(text: str) -> bool:
    return bool(re.fullmatch(r"(?:cancel|cancel booking|stop)", text.strip().lower()))


def _choose_slot(text: str, slots: list[dict[str, str]]) -> dict[str, str] | None:
    normalized = text.strip().lower()
    for slot in slots:
        if normalized == slot["id"].lower():
            return slot
    ordinal = re.search(r"\b(?:option\s*)?(\d{1,2})\b", normalized)
    if ordinal is None:
        numbers = {
            "first": 1,
            "1st": 1,
            "second": 2,
            "2nd": 2,
            "third": 3,
            "3rd": 3,
            "fourth": 4,
            "4th": 4,
            "fifth": 5,
            "5th": 5,
        }
        number = next(
            (value for word, value in numbers.items() if word in normalized), None
        )
    else:
        number = int(ordinal.group(1))
    if number is None or not 1 <= number <= len(slots):
        return None
    return slots[number - 1]


def make_router_node(
    router_model: StructuredRouter | None = None,
) -> Callable[[AgentState], dict[str, object]]:
    def node(state: AgentState) -> dict[str, object]:
        return router_node(state, router_model=router_model)

    return node


def route_from_decision(state: AgentState) -> str:
    intent = state.get("intent")
    if intent not in {"faq", "booking", "emergency", "clarifying"}:
        raise ValueError("Router did not produce a valid intent")
    return intent
