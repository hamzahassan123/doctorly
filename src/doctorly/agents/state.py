from typing import Annotated, Literal, NotRequired, TypedDict
from uuid import UUID

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages


class AgentState(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]
    patient_id: UUID
    intent: NotRequired[Literal["faq", "booking", "emergency", "clarifying"]]
    retrieved_context: NotRequired[list[dict[str, str]]]
    available_slots: NotRequired[list[dict[str, str]]]
    response: NotRequired[str]
    emergency_category: NotRequired[str | None]
    safety_caution: NotRequired[bool]
    conversation_id: NotRequired[UUID]
    booking_active: NotRequired[bool]
    booking_preferences: NotRequired[dict[str, object]]
    booking_slots: NotRequired[list[dict[str, str]]]
    pending_booking_slot: NotRequired[dict[str, str]]
    manual_review_required: NotRequired[bool]
    appointment_id: NotRequired[str]
    awaiting_confirmation: NotRequired[bool]
