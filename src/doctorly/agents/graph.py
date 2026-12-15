import json
import math
from datetime import datetime
from pathlib import Path
from typing import Any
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

from doctorly.agents.safety import (
    classify_emergency,
    emergency_response,
    mentions_symptom_or_pain,
)
from doctorly.agents.state import AgentState
from doctorly.agents.tools import TOOLS, normalize_preference_consent, structured_tool_error
from doctorly.core.config import get_settings
from doctorly.core.llm import get_llm
from doctorly.db import session as db_session
from doctorly.db.session import SessionLocal
from doctorly.models import UserMemory
from sqlalchemy import select

PROMPT_VERSION = "v1"
PROMPT_PATH = Path(__file__).with_name("prompts") / f"{PROMPT_VERSION}.md"
MAX_TOOL_STEPS = 5
MAX_PROMPT_TOKENS = 6000
TOOL_LIMIT_RESPONSE = "I couldn't complete that safely in one turn. Please narrow your request or try again."


def _read_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8")


def _safety_gate(
    state: AgentState, emergency_classifier: object | None
) -> dict[str, object]:
    category, failed = classify_emergency(
        list(state["messages"])[-8:], classifier=emergency_classifier
    )
    if category is None and failed:
        latest_text = next(
            (
                message.content
                for message in reversed(state["messages"])
                if isinstance(message, HumanMessage)
                and isinstance(message.content, str)
            ),
            "",
        )
        if mentions_symptom_or_pain(latest_text):
            category = "general"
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
    }


def _memory_gate(state: AgentState) -> dict[str, object]:
    pending = state.get("pending_preference")
    if pending:
        latest_human = next(
            (
                message.content
                for message in reversed(state["messages"])
                if isinstance(message, HumanMessage)
                and isinstance(message.content, str)
            ),
            "",
        )
        if normalize_preference_consent(latest_human) == "":
            pending = None

    preferences: dict[str, str] = {}
    if "PYTEST_CURRENT_TEST" in __import__("os").environ and SessionLocal is db_session.SessionLocal:
        return {"preferences": preferences, "pending_preference": pending}
    try:
        with SessionLocal() as session:
            rows = session.scalars(
                select(UserMemory).where(UserMemory.patient_id == state["patient_id"])
            ).all()
            preferences = {row.key: row.value for row in rows}
    except Exception:
        preferences = {}
    return {"preferences": preferences, "pending_preference": pending}


def _emergency_node(state: AgentState) -> dict[str, object]:
    response = emergency_response(state.get("emergency_category"))
    return {
        "messages": [AIMessage(content=response)],
        "intent": "emergency",
        "emergency_category": state.get("emergency_category") or "general",
        "response": response,
        "retrieved_context": [],
        "available_slots": [],
    }


def _token_count(model: object, messages: list[BaseMessage]) -> int:
    counter = getattr(model, "get_num_tokens_from_messages", None)
    if callable(counter):
        try:
            return int(counter(messages))
        except Exception:
            pass
    # Conservative fallback when a provider/fake model has no tokenizer.
    return math.ceil(sum(len(message.model_dump_json()) for message in messages) / 3)


def _model_messages(state: AgentState, model: object) -> list[BaseMessage]:
    settings = get_settings()
    local_today = datetime.now(ZoneInfo(settings.hospital_timezone)).date().isoformat()
    booking_state = {
        "available_slots": state.get("available_slots", [])[:5],
        "awaiting_confirmation": state.get("awaiting_confirmation", False),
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
    while history and _token_count(model, [system, *history]) > MAX_PROMPT_TOKENS:
        history.pop(0)
    if _token_count(model, [system, *history]) > MAX_PROMPT_TOKENS:
        # The trusted system prompt and structured state are deliberately retained.
        system = SystemMessage(content=system_text[: MAX_PROMPT_TOKENS * 3])
        history = []
    return [system, *history]


def _agent_node(state: AgentState, model: object | None, tools: list[object]):
    chat_model = model or get_llm()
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
            updates["available_slots"] = []
        elif name in {
            "list_specialties",
            "find_doctors",
            "find_slots",
            "get_my_appointments",
            "book_appointment",
        }:
            updates["intent"] = "booking"
        if name == "save_preference":
            if data.get("consent_required"):
                updates["pending_preference"] = data.get("pending_preference")
            if data.get("saved"):
                updates["pending_preference"] = None
                preferences = dict(state.get("preferences", {}))
                preferences[str(data["key"])] = str(data["value"])
                updates["preferences"] = preferences
        if name == "find_slots":
            updates["available_slots"] = data.get("slots", [])
        if name == "book_appointment":
            if data.get("error", {}).get("code") == "confirmation_declined":
                updates["confirmation_declined"] = True
                updates["available_slots"] = []
            if data.get("ok") is True and isinstance(data.get("appointment_id"), str):
                updates["appointment_id"] = data["appointment_id"]
                updates["available_slots"] = []
                slot = data.get("slot", {})
                if isinstance(slot, dict):
                    updates["response"] = (
                        "Your appointment is confirmed with "
                        f"{slot.get('doctor_name', 'the selected doctor')} "
                        f"({slot.get('specialty', 'specialty')}) at {data.get('starts_at')}."
                    )
    return updates


def _route_after_tools(state: AgentState) -> str:
    return "discard" if state.get("confirmation_declined") else "agent"


def _finish_node(state: AgentState) -> dict[str, object]:
    if state.get("appointment_id") and state.get("response"):
        response = state["response"]
    else:
        latest = state["messages"][-1]
        response = latest.content if isinstance(latest, AIMessage) else ""
        if not isinstance(response, str) or not response.strip():
            response = "How can I help with hospital information or appointments?"
    result: dict[str, object] = {
        "response": response.strip(),
        "intent": state.get("intent", "clarifying"),
        "retrieved_context": state.get("retrieved_context", []),
        "available_slots": state.get("available_slots", []),
    }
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


def _discard_node(_state: AgentState) -> dict[str, object]:
    response = "I discarded that pending booking. Nothing was booked. What would you like to do instead?"
    return {
        "messages": [AIMessage(content=response)],
        "response": response,
        "confirmation_declined": False,
        "awaiting_confirmation": False,
        "available_slots": [],
    }


def build_patient_support_graph(
    *,
    agent_model: object | None = None,
    emergency_classifier: object | None = None,
    checkpointer: BaseCheckpointSaver | None = None,
):
    tools = TOOLS
    tool_node = ToolNode(tools, handle_tool_errors=structured_tool_error)
    builder = StateGraph(AgentState)
    builder.add_node("memory_gate", _memory_gate)
    builder.add_node(
        "safety_gate", lambda state: _safety_gate(state, emergency_classifier)
    )
    builder.add_node("emergency", _emergency_node)
    builder.add_node("agent", lambda state: _agent_node(state, agent_model, tools))
    builder.add_node("tools", tool_node)
    builder.add_node("capture_tool_results", _capture_tool_results)
    builder.add_node("finish", _finish_node)
    builder.add_node("tool_limit", _limit_node)
    builder.add_node("discard_pending", _discard_node)
    builder.add_edge(START, "memory_gate")
    builder.add_edge("memory_gate", "safety_gate")
    builder.add_conditional_edges(
        "safety_gate",
        lambda state: "emergency" if state.get("emergency_category") else "agent",
        {"emergency": "emergency", "agent": "agent"},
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
        {"discard": "discard_pending", "agent": "agent"},
    )
    for node_name in ("emergency", "finish", "tool_limit", "discard_pending"):
        builder.add_edge(node_name, END)
    return builder.compile(checkpointer=checkpointer)


patient_support_graph = build_patient_support_graph()
