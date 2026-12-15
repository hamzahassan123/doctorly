from typing import Annotated, Literal, NotRequired, TypedDict
from uuid import UUID

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages


class AgentState(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]
    patient_id: UUID
    conversation_id: NotRequired[UUID]
    intent: NotRequired[Literal["faq", "booking", "emergency", "clarifying"]]
    retrieved_context: NotRequired[list[dict[str, str]]]
    available_slots: NotRequired[list[dict[str, str]]]
    response: NotRequired[str]
    emergency_category: NotRequired[str | None]
    emergency_safety_fired: NotRequired[bool]
    safety_caution: NotRequired[bool]
    tool_steps: NotRequired[int]
    confirmation_declined: NotRequired[bool]
    appointment_id: NotRequired[str]
    awaiting_confirmation: NotRequired[bool]
    preferences: NotRequired[dict[str, str]]
    pending_preference: NotRequired[dict[str, str] | None]
