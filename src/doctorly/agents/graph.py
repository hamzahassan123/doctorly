import json
import math
import os
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode
from sqlalchemy import select

from doctorly.agents.booking_rules import (
    is_cancel_request,
    is_confirmation_only,
    slot_selection_index,
    specialty_key,
)
from doctorly.agents.safety import classify_emergency, localized_emergency_response
from doctorly.agents import tools as agent_tools
from doctorly.agents.state import AgentState
from doctorly.agents.tools import TOOLS, normalize_preference_consent, structured_tool_error
from doctorly.core.config import get_settings
from doctorly.core.llm import get_cached_llm
from doctorly.db import session as db_session
from doctorly.db.session import SessionLocal
from doctorly.models import PatientProfile, UserMemory

PROMPT_VERSION = "v2"
PROMPT_PATH = Path(__file__).with_name("prompts") / f"{PROMPT_VERSION}.md"
MAX_TOOL_STEPS = 5
MAX_PROMPT_TOKENS = 6000
TOOL_LIMIT_RESPONSE = "I couldn't complete that safely in one turn. Please narrow your request or try again."
DISCARD_RESPONSE = (
    "I discarded that pending booking. Nothing was booked. What would you like to do instead?"
)
CANCELLED_RESPONSE = (
    "Okay, I've cancelled this booking request. Nothing was booked. "
    "If you'd like to start again, just tell me which specialty you need."
)
KEPT_APPOINTMENT_RESPONSE = "Okay, I kept your appointment. Nothing was cancelled."
KEPT_ORIGINAL_TIME_RESPONSE = (
    "Okay, I kept your original appointment time. Nothing was changed."
)
RESCHEDULE_STOPPED_RESPONSE = (
    "Okay, I've stopped rescheduling. Your original appointment is unchanged."
)

# Fields that describe one booking or reschedule attempt. Cleared on cancel
# and after a completed change; patient details are kept for the next one.
_BOOKING_RESET: dict[str, object] = {
    "specialty_request": None,
    "specialty_label": None,
    "available_slots": [],
    "selected_slot_id": None,
    "awaiting_confirmation": False,
    "reschedule_target": None,
}


def _read_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8")


_REAL_ACTIVE_SPECIALTIES = agent_tools._active_specialties


def _specialty_catalog() -> list[str]:
    """Specialties with active doctors, shown to the model so it can map the
    patient's wording (typos, lay terms, Roman Urdu) to an exact name."""
    if (
        "PYTEST_CURRENT_TEST" in os.environ
        and agent_tools._active_specialties is _REAL_ACTIVE_SPECIALTIES
        and agent_tools.SessionLocal is db_session.SessionLocal
    ):
        # Unit tests without a patched catalog must not reach the dev database.
        return []
    try:
        return agent_tools._active_specialties()
    except Exception:
        # The tools still validate specialties; the prompt just loses the hint.
        return []


def message_text(content: object) -> str:
    """Plain text of a message body.

    Gemini 3.x models return content as a list of parts (text blocks plus
    thought signatures) rather than a string. Treating that list as "no
    text" produced the generic fallback reply on almost every turn.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and part.get("type", "text") == "text":
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    return ""


def _latest_human_text(state: AgentState) -> str:
    return next(
        (
            message_text(message.content)
            for message in reversed(state["messages"])
            if isinstance(message, HumanMessage)
        ),
        "",
    )


def format_slot_time(value: object) -> str:
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return str(value)
    return moment.strftime("%a %d %b, %I:%M %p").replace(" 0", " ")


def _describe_slot(slot: dict[str, str], index: int) -> str:
    return (
        f"option {index}: {slot.get('doctor_name', 'the doctor')} "
        f"({slot.get('specialty', 'specialty')}) on {format_slot_time(slot.get('starts_at'))}"
    )


def _safety_gate(
    state: AgentState, emergency_classifier: object | None
) -> dict[str, object]:
    # Rule matches route to the emergency reply. A classifier outage is only
    # possible for messages that mention a symptom or urgency (ordinary
    # booking turns never reach the classifier), and it adds the caution
    # notice instead of hijacking the turn with an emergency reply.
    category, failed = classify_emergency(
        list(state["messages"])[-8:], classifier=emergency_classifier
    )
    return {
        "emergency_category": category,
        "emergency_safety_fired": (
            state.get("emergency_safety_fired", False) or category is not None
        ),
        "safety_caution": failed,
        "intent": "clarifying",
        "retrieved_context": [],
        "response": "",
        "appointment_id": "",
        "tool_steps": 0,
        "confirmation_declined": False,
        "awaiting_confirmation": False,
        "slots_offered": False,
        "details_just_set": False,
        # Explicit defaults so injected tool state never hits a missing key.
        "available_slots": state.get("available_slots", []),
        "specialty_request": state.get("specialty_request"),
        "specialty_label": state.get("specialty_label"),
        "patient_details": state.get("patient_details"),
        "profile_details": state.get("profile_details"),
        "selected_slot_id": state.get("selected_slot_id"),
        "my_appointments": state.get("my_appointments", []),
        "reschedule_target": state.get("reschedule_target"),
        "appointment_action": None,
        "declined_action": state.get("declined_action"),
    }


def _memory_gate(state: AgentState) -> dict[str, object]:
    pending = state.get("pending_preference")
    if pending and normalize_preference_consent(_latest_human_text(state)) == "":
        pending = None

    preferences: dict[str, str] = {}
    profile_details = state.get("profile_details")
    if "PYTEST_CURRENT_TEST" in os.environ and SessionLocal is db_session.SessionLocal:
        return {
            "preferences": preferences,
            "pending_preference": pending,
            "profile_details": profile_details,
        }
    try:
        with SessionLocal() as session:
            rows = session.scalars(
                select(UserMemory).where(UserMemory.patient_id == state["patient_id"])
            ).all()
            preferences = {row.key: row.value for row in rows}
    except Exception:
        preferences = {}
    try:
        with SessionLocal() as session:
            profile = session.get(PatientProfile, state["patient_id"])
            if isinstance(profile, PatientProfile):
                # Only include fields that exist, so the model never sees an
                # empty phone it might paper over with a placeholder.
                profile_details = {"full_name": profile.full_name}
                if profile.phone_number:
                    profile_details["phone_number"] = profile.phone_number
    except Exception:
        pass
    return {
        "preferences": preferences,
        "pending_preference": pending,
        "profile_details": profile_details,
    }


def _emergency_node(
    state: AgentState, translator: object | None = None
) -> dict[str, object]:
    # Reply in the conversation's language; recent turns keep it consistent
    # when the latest message alone is unclear.
    response = localized_emergency_response(
        state.get("emergency_category"),
        list(state["messages"])[-8:],
        translator=translator,
    )
    return {
        "messages": [AIMessage(content=response)],
        "intent": "emergency",
        "emergency_category": state.get("emergency_category") or "general",
        "response": response,
        "retrieved_context": [],
        "available_slots": [],
    }


def _book_call(slot_id: str) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[
            {
                "name": "book_appointment",
                "args": {"slot_id": slot_id},
                "id": f"select-{uuid4().hex[:16]}",
                "type": "tool_call",
            }
        ],
    )


def _details_request(state: AgentState, slot: dict[str, str], index: int) -> str:
    profile = state.get("profile_details") or {}
    chosen = _describe_slot(slot, index)
    if profile.get("full_name") and profile.get("phone_number"):
        return (
            f"Got it: {chosen}. Should I book it under {profile['full_name']}, "
            f"phone {profile['phone_number']}? Reply \"yes\", or send the patient's "
            "full name and phone number if they are different."
        )
    return (
        f"Got it: {chosen}. Before I can hold this time, please share the "
        "patient's full name and a contact phone number."
    )


def _reschedule_call(slot_id: str) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[
            {
                "name": "reschedule_appointment",
                "args": {"new_slot_id": slot_id},
                "id": f"reschedule-{uuid4().hex[:16]}",
                "type": "tool_call",
            }
        ],
    )


def _booking_router(state: AgentState) -> dict[str, object]:
    """Deterministic handling of control replies, before any model call.

    Cancel requests, slot numbers and the "use my profile details" yes are
    resolved here against the stored booking state, so they cannot be
    misread by the model or mapped onto the wrong specialty's slot list.
    """
    # A declined confirmation only colours the very next reply.
    return {"declined_action": None, **_route_control_reply(state)}


def _route_control_reply(state: AgentState) -> dict[str, object]:
    text = _latest_human_text(state)
    slots: list[dict[str, str]] = list(state.get("available_slots") or [])
    rescheduling = state.get("reschedule_target")

    if is_cancel_request(text):
        declined = state.get("declined_action")
        in_progress = bool(
            state.get("specialty_request") or slots or state.get("selected_slot_id")
        )
        if declined == "cancel":
            reply = KEPT_APPOINTMENT_RESPONSE
        elif declined == "reschedule":
            reply = KEPT_ORIGINAL_TIME_RESPONSE
        elif rescheduling:
            reply = RESCHEDULE_STOPPED_RESPONSE
        elif in_progress or declined == "book":
            reply = CANCELLED_RESPONSE
        else:
            # Nothing in progress: "cancel my booking" means an existing
            # appointment. The agent looks it up and asks for confirmation.
            return {}
        return {
            "messages": [AIMessage(content=reply)],
            **_BOOKING_RESET,
            "patient_details": None,
            "intent": "booking",
        }

    index = slot_selection_index(text)
    if index is not None and slots:
        if not 1 <= index <= len(slots):
            reply = f"Please choose one of the listed options, 1 to {len(slots)}."
            return {"messages": [AIMessage(content=reply)], "intent": "booking"}
        slot = slots[index - 1]
        requested = state.get("specialty_request")
        slot_specialty = str(slot.get("specialty", ""))
        if requested and (specialty_key(slot_specialty) or slot_specialty.casefold()) != requested:
            label = state.get("specialty_label") or requested
            reply = (
                f"Those times were for {slot_specialty}, but you asked for {label}. "
                f"Tell me a preferred day and I'll look up {label} times."
            )
            return {
                "messages": [AIMessage(content=reply)],
                "available_slots": [],
                "selected_slot_id": None,
                "intent": "booking",
            }
        if rescheduling:
            # Moving an existing appointment: the patient's details are
            # already on it, so go straight to the confirmation button.
            return {
                "messages": [_reschedule_call(slot["id"])],
                "selected_slot_id": slot["id"],
                "intent": "booking",
            }
        if not state.get("patient_details"):
            return {
                "messages": [AIMessage(content=_details_request(state, slot, index))],
                "selected_slot_id": slot["id"],
                "intent": "booking",
            }
        return {
            "messages": [_book_call(slot["id"])],
            "selected_slot_id": slot["id"],
            "intent": "booking",
        }

    selected_id = state.get("selected_slot_id")
    profile = state.get("profile_details") or {}
    if (
        selected_id
        and not rescheduling
        and not state.get("patient_details")
        and profile.get("full_name")
        and profile.get("phone_number")
        and not state.get("pending_preference")
        and is_confirmation_only(text)
        and any(slot.get("id") == selected_id for slot in slots)
    ):
        return {
            "messages": [_book_call(selected_id)],
            "patient_details": {
                "full_name": profile["full_name"],
                "phone_number": profile["phone_number"],
            },
            "intent": "booking",
        }

    # Track the specialty the patient asks for so the tools can enforce it.
    # Lay words ("skin", "child") only start a request; switching an
    # existing request needs clinical wording ("dermatologist").
    current = state.get("specialty_request")
    key = specialty_key(text, lay_terms=current is None)
    if key and key != current:
        return {
            "specialty_request": key,
            "specialty_label": None,
            "available_slots": [],
            "selected_slot_id": None,
        }
    return {}


def _route_router(state: AgentState) -> str:
    latest = state["messages"][-1]
    if isinstance(latest, AIMessage):
        return "tools" if latest.tool_calls else "finish"
    return "agent"


def _token_count(_model: object, messages: list[BaseMessage]) -> int:
    # Local estimate only. Provider tokenizers (Gemini's count_tokens) are a
    # network round trip per message, which multiplied turn latency.
    return math.ceil(sum(len(message.model_dump_json()) for message in messages) / 3)


def _model_messages(state: AgentState, model: object) -> list[BaseMessage]:
    settings = get_settings()
    local_today = datetime.now(ZoneInfo(settings.hospital_timezone)).date().isoformat()
    booking_state = {
        "available_specialties": _specialty_catalog(),
        "requested_specialty": state.get("specialty_label")
        or state.get("specialty_request"),
        "patient_details": state.get("patient_details"),
        "profile_details_on_file": state.get("profile_details"),
        "selected_slot_id": state.get("selected_slot_id"),
        "available_slots": [
            {
                "option": slot.get("option", str(index)),
                "id": slot.get("id"),
                "doctor_name": slot.get("doctor_name"),
                "specialty": slot.get("specialty"),
                "starts_at": slot.get("starts_at"),
            }
            for index, slot in enumerate(state.get("available_slots", [])[:5], start=1)
        ],
        "awaiting_confirmation": state.get("awaiting_confirmation", False),
        "my_appointments": [
            {
                key: item.get(key)
                for key in ("option", "id", "status", "doctor_name", "specialty", "starts_at")
            }
            for item in state.get("my_appointments", [])[:10]
        ],
        "rescheduling_appointment": state.get("reschedule_target"),
    }
    system_text = (
        f"{_read_prompt()}\n\nHospital-local date: {local_today} "
        f"({settings.hospital_timezone}).\nStructured booking state (JSON): "
        f"{json.dumps(booking_state, ensure_ascii=False, default=str)}"
        f"\nPatient preferences (JSON): "
        f"{json.dumps(state.get('preferences', {}), ensure_ascii=False)}"
        "\nIf the patient states one of the three allowed preferences, call save_preference with the key and value. "
        "Do not claim it is saved: ask exactly 'Shall I remember this for next time?' and wait for the patient."
    )
    system = SystemMessage(content=system_text)
    history = list(state["messages"])[-24:]
    # Never start the window on a tool result whose tool call was trimmed.
    while history and isinstance(history[0], ToolMessage):
        history.pop(0)
    while history and _token_count(model, [system, *history]) > MAX_PROMPT_TOKENS:
        history.pop(0)
        while history and isinstance(history[0], ToolMessage):
            history.pop(0)
    if _token_count(model, [system, *history]) > MAX_PROMPT_TOKENS:
        # The trusted system prompt and structured state are deliberately retained.
        system = SystemMessage(content=system_text[: MAX_PROMPT_TOKENS * 3])
        history = []
    return [system, *history]


def _agent_node(state: AgentState, model: object | None, tools: list[object]):
    chat_model = model or get_cached_llm()
    response = chat_model.bind_tools(tools).invoke(_model_messages(state, chat_model))
    if not isinstance(response, AIMessage):
        raise TypeError("The tool-calling model must return an AIMessage")
    return {"messages": [response]}


def _route_agent(state: AgentState) -> str:
    latest = state["messages"][-1]
    if not isinstance(latest, AIMessage) or not latest.tool_calls:
        return "finish"
    if int(state.get("tool_steps", 0)) + len(latest.tool_calls) > MAX_TOOL_STEPS:
        return "limit"
    return "tools"


def _tool_result_data(message: ToolMessage) -> dict[str, Any] | None:
    content = message.content
    if not isinstance(content, str):
        content = json.dumps(content, default=str)
    try:
        value = json.loads(content)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _capture_tool_results(state: AgentState) -> dict[str, object]:
    latest_ai_index = next(
        (
            index
            for index in range(len(state["messages"]) - 1, -1, -1)
            if isinstance(state["messages"][index], AIMessage)
            and state["messages"][index].tool_calls
        ),
        -1,
    )
    latest_ai = state["messages"][latest_ai_index] if latest_ai_index >= 0 else None
    updates: dict[str, object] = {
        "tool_steps": int(state.get("tool_steps", 0))
        + (len(latest_ai.tool_calls) if latest_ai else 1)
    }
    tool_messages = [
        message
        for message in state["messages"][latest_ai_index + 1 :]
        if isinstance(message, ToolMessage)
    ]
    for message in tool_messages:
        data = _tool_result_data(message)
        if data is None:
            continue
        name = message.name or ""
        if not name:
            call_id = getattr(message, "tool_call_id", None)
            name = next(
                (
                    str(call.get("name", ""))
                    for call in (latest_ai.tool_calls if latest_ai else [])
                    if str(call.get("id", "")) == str(call_id)
                ),
                "",
            )
        if name == "search_faq":
            docs = data.get("documents", [])
            updates["intent"] = "faq"
            updates["retrieved_context"] = docs if isinstance(docs, list) else []
        elif name in {"list_branches", "find_lab_test", "find_radiology_service"}:
            updates["intent"] = "faq"
        elif name in {
            "list_specialties",
            "find_doctors",
            "find_slots",
            "set_patient_details",
            "get_my_appointments",
            "book_appointment",
            "cancel_appointment",
            "start_reschedule",
            "reschedule_appointment",
        }:
            updates["intent"] = "booking"
        if name == "get_my_appointments" and data.get("ok") is True:
            rows = data.get("appointments", [])
            updates["my_appointments"] = rows if isinstance(rows, list) else []
        if name == "start_reschedule" and data.get("ok") is True:
            target = data.get("reschedule_target")
            if isinstance(target, dict):
                specialty = str(target.get("specialty", ""))
                updates["reschedule_target"] = target
                updates["specialty_request"] = (
                    specialty_key(specialty) or specialty.casefold() or None
                )
                updates["specialty_label"] = specialty or None
                updates["available_slots"] = []
                updates["selected_slot_id"] = None
        if (
            name in {"book_appointment", "cancel_appointment", "reschedule_appointment"}
            and data.get("error", {}).get("code") == "confirmation_declined"
        ):
            updates["declined_action"] = data.get("action")
        if name == "cancel_appointment":
            if data.get("error", {}).get("code") == "confirmation_declined":
                updates["confirmation_declined"] = True
            if data.get("ok") is True:
                appointment = data.get("appointment", {})
                appointment = appointment if isinstance(appointment, dict) else {}
                updates["appointment_id"] = str(data.get("cancelled_appointment_id", ""))
                updates["appointment_action"] = "cancelled"
                updates["my_appointments"] = []
                updates.update(_BOOKING_RESET)
                updates["response"] = (
                    "Your appointment with "
                    f"{appointment.get('doctor_name', 'the doctor')} "
                    f"({appointment.get('specialty', 'specialty')}) on "
                    f"{format_slot_time(appointment.get('starts_at'))} is cancelled. "
                    "That time is now free for other patients."
                )
        if name == "reschedule_appointment":
            if data.get("error", {}).get("code") == "confirmation_declined":
                updates["confirmation_declined"] = True
            if data.get("ok") is True and isinstance(data.get("appointment_id"), str):
                slot = data.get("slot", {})
                slot = slot if isinstance(slot, dict) else {}
                previous = data.get("previous", {})
                previous = previous if isinstance(previous, dict) else {}
                updates["appointment_id"] = data["appointment_id"]
                updates["appointment_action"] = "rescheduled"
                updates["my_appointments"] = []
                updates.update(_BOOKING_RESET)
                updates["response"] = (
                    "Done. Your appointment is moved to "
                    f"{format_slot_time(data.get('starts_at'))} with "
                    f"{slot.get('doctor_name', 'the doctor')} "
                    f"({slot.get('specialty', 'specialty')}). The previous time, "
                    f"{format_slot_time(previous.get('starts_at'))}, is cancelled."
                )
        if name == "save_preference":
            if data.get("consent_required"):
                updates["pending_preference"] = data.get("pending_preference")
            if data.get("saved"):
                updates["pending_preference"] = None
                preferences = dict(state.get("preferences", {}))
                preferences[str(data["key"])] = str(data["value"])
                updates["preferences"] = preferences
        if name == "find_slots" and data.get("ok") is not False:
            slots = data.get("slots", [])
            slots = slots if isinstance(slots, list) else []
            updates["available_slots"] = slots
            updates["slots_offered"] = bool(slots)
            updates["selected_slot_id"] = None
            resolved = data.get("specialty_request")
            if not resolved and slots:
                first = str(slots[0].get("specialty", ""))
                resolved = specialty_key(first) or first.casefold()
            if resolved:
                updates["specialty_request"] = resolved
            if data.get("specialty_label"):
                updates["specialty_label"] = data["specialty_label"]
        if name == "set_patient_details" and data.get("ok") is True:
            details = data.get("patient_details")
            if isinstance(details, dict):
                updates["patient_details"] = details
                updates["details_just_set"] = True
        if name == "book_appointment":
            if data.get("error", {}).get("code") == "confirmation_declined":
                updates["confirmation_declined"] = True
                updates["available_slots"] = []
            if data.get("ok") is True and isinstance(data.get("appointment_id"), str):
                updates["appointment_id"] = data["appointment_id"]
                updates["appointment_action"] = "booked"
                updates["my_appointments"] = []
                updates.update(_BOOKING_RESET)
                slot = data.get("slot", {})
                if isinstance(slot, dict):
                    updates["response"] = (
                        "Your appointment is confirmed with "
                        f"{slot.get('doctor_name', 'the selected doctor')} "
                        f"({slot.get('specialty', 'specialty')}) on "
                        f"{format_slot_time(data.get('starts_at'))}."
                    )
    return updates


def _route_after_tools(state: AgentState) -> str:
    if state.get("confirmation_declined"):
        return "discard"
    if state.get("appointment_id") and state.get("response"):
        # The confirmation text is fixed; no extra model call is needed.
        return "finish"
    selected = state.get("selected_slot_id")
    if (
        state.get("details_just_set")
        and selected
        and any(slot.get("id") == selected for slot in state.get("available_slots", []))
    ):
        return "auto_book"
    return "agent"


def _auto_book_node(state: AgentState) -> dict[str, object]:
    """Details were just collected for an already-selected slot: request the
    confirmation button directly instead of asking the model again."""
    return {
        "messages": [_book_call(str(state.get("selected_slot_id")))],
        "details_just_set": False,
    }


def _fallback_response(state: AgentState) -> str:
    slots = state.get("available_slots") or []
    label = state.get("specialty_label") or state.get("specialty_request")
    if state.get("selected_slot_id") and not state.get("patient_details"):
        return (
            "Please share the patient's full name and a contact phone number so "
            "I can hold that time."
        )
    if slots:
        return (
            f"Please reply with the option number (1 to {len(slots)}) of the time "
            "you'd like, or tell me another day or time."
        )
    if label:
        return f"Which day or time of day suits you for {label}?"
    return (
        "I can help you book an appointment or answer questions about the "
        "hospital. Which specialty do you need, or what would you like to know?"
    )


def _finish_node(state: AgentState) -> dict[str, object]:
    if state.get("appointment_id") and state.get("response"):
        response = state["response"]
    else:
        latest = state["messages"][-1]
        response = message_text(latest.content) if isinstance(latest, AIMessage) else ""
        if not response.strip():
            response = _fallback_response(state)
    result: dict[str, object] = {
        "response": response.strip(),
        "intent": state.get("intent", "clarifying"),
        "retrieved_context": state.get("retrieved_context", []),
        # Only show slot buttons on the turn that produced them; earlier lists
        # are not re-sent with every later reply. This is a separate key so the
        # stored slot list (needed to resolve "option 2" later) is untouched.
        "visible_slots": (
            state.get("available_slots", []) if state.get("slots_offered") else []
        ),
    }
    if state.get("appointment_action"):
        result["appointment_action"] = state["appointment_action"]
    for key in (
        "appointment_id",
        "awaiting_confirmation",
        "pending_slot_id",
        "pending_preference",
        "emergency_category",
        "safety_caution",
    ):
        if key in state and (key != "appointment_id" or state[key]):
            result[key] = state[key]
    return result


def _limit_node(_state: AgentState) -> dict[str, object]:
    return {
        "messages": [AIMessage(content=TOOL_LIMIT_RESPONSE)],
        "response": TOOL_LIMIT_RESPONSE,
        "intent": "clarifying",
        "available_slots": [],
    }


def _discard_node(state: AgentState) -> dict[str, object]:
    response = {
        "cancel": KEPT_APPOINTMENT_RESPONSE,
        "reschedule": KEPT_ORIGINAL_TIME_RESPONSE,
    }.get(str(state.get("declined_action")), DISCARD_RESPONSE)
    return {
        "messages": [AIMessage(content=response)],
        "response": response,
        "confirmation_declined": False,
        "awaiting_confirmation": False,
        "available_slots": [],
        "selected_slot_id": None,
        "reschedule_target": None,
    }


def build_patient_support_graph(
    *,
    agent_model: object | None = None,
    emergency_classifier: object | None = None,
    emergency_translator: object | None = None,
    checkpointer: BaseCheckpointSaver | None = None,
):
    tools = TOOLS
    tool_node = ToolNode(tools, handle_tool_errors=structured_tool_error)
    builder = StateGraph(AgentState)
    builder.add_node("memory_gate", _memory_gate)
    builder.add_node(
        "safety_gate", lambda state: _safety_gate(state, emergency_classifier)
    )
    builder.add_node(
        "emergency", lambda state: _emergency_node(state, emergency_translator)
    )
    builder.add_node("booking_router", _booking_router)
    builder.add_node("agent", lambda state: _agent_node(state, agent_model, tools))
    builder.add_node("tools", tool_node)
    builder.add_node("capture_tool_results", _capture_tool_results)
    builder.add_node("auto_book", _auto_book_node)
    builder.add_node("finish", _finish_node)
    builder.add_node("tool_limit", _limit_node)
    builder.add_node("discard_pending", _discard_node)
    builder.add_edge(START, "memory_gate")
    builder.add_edge("memory_gate", "safety_gate")
    builder.add_conditional_edges(
        "safety_gate",
        lambda state: "emergency" if state.get("emergency_category") else "booking_router",
        {"emergency": "emergency", "booking_router": "booking_router"},
    )
    builder.add_conditional_edges(
        "booking_router",
        _route_router,
        {"tools": "tools", "finish": "finish", "agent": "agent"},
    )
    builder.add_conditional_edges(
        "agent",
        _route_agent,
        {"tools": "tools", "finish": "finish", "limit": "tool_limit"},
    )
    builder.add_edge("tools", "capture_tool_results")
    builder.add_conditional_edges(
        "capture_tool_results",
        _route_after_tools,
        {
            "discard": "discard_pending",
            "finish": "finish",
            "auto_book": "auto_book",
            "agent": "agent",
        },
    )
    builder.add_edge("auto_book", "tools")
    for node_name in ("emergency", "finish", "tool_limit", "discard_pending"):
        builder.add_edge(node_name, END)
    return builder.compile(checkpointer=checkpointer)


patient_support_graph = build_patient_support_graph()
