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
    # Booking progress, carried across turns by the checkpointer.
    specialty_request: NotRequired[str | None]
    specialty_label: NotRequired[str | None]
    patient_details: NotRequired[dict[str, str] | None]
    profile_details: NotRequired[dict[str, str] | None]
    selected_slot_id: NotRequired[str | None]
    # True only on the turn that produced a fresh slot list.
    slots_offered: NotRequired[bool]
    # Slot buttons to show with this turn's reply (empty unless just found).
    visible_slots: NotRequired[list[dict[str, str]]]
    # True right after set_patient_details succeeds within the current turn.
    details_just_set: NotRequired[bool]
    # Appointment management: the patient's last listed appointments, the
    # appointment being moved, and what the latest completed change was.
    my_appointments: NotRequired[list[dict[str, str]]]
    reschedule_target: NotRequired[dict[str, str] | None]
    appointment_action: NotRequired[Literal["booked", "cancelled", "rescheduled"] | None]
    # The confirmation the patient just declined ("book", "cancel" or
    # "reschedule"); read and cleared on the next turn.
    declined_action: NotRequired[str | None]
