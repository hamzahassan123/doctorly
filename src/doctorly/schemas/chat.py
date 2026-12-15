from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field

from doctorly.schemas.common import ApiSchema


class ChatRequest(ApiSchema):
    message: str = Field(min_length=1, max_length=4000)


class ChatResponse(ApiSchema):
    intent: Literal["faq", "booking", "emergency", "clarifying"]
    response: str
    retrieved_context: list[dict[str, str]]
    available_slots: list[dict[str, str]]


class ConversationCreate(ApiSchema):
    title: str | None = Field(default=None, max_length=160)


class ConversationRead(ApiSchema):
    id: UUID
    title: str | None
    review_status: Literal["active", "pending_review"]
    created_at: datetime
    updated_at: datetime


class ConversationMessageCreate(ApiSchema):
    client_message_id: UUID
    message: str = Field(min_length=1, max_length=4000)


class BookingConfirmationRequest(ApiSchema):
    client_message_id: UUID
    pending_slot_id: UUID


class ConversationMessageRead(ApiSchema):
    id: UUID
    role: Literal["user", "assistant", "staff"]
    content: str
    metadata_json: dict[str, object]
    created_at: datetime


class ConversationDetail(ApiSchema):
    conversation: ConversationRead
    messages: list[ConversationMessageRead]


class StaffReviewRead(ApiSchema):
    conversation_id: UUID
    patient_id: UUID
    title: str | None
    updated_at: datetime
    last_message: str | None


class StaffReviewDecision(ApiSchema):
    approved: bool
