from datetime import UTC, datetime
from uuid import UUID, uuid5

from fastapi import APIRouter, Depends, HTTPException, Request, status
from langgraph.types import Command
from sqlalchemy.orm import Session

from doctorly.api.routes.chat import graph_for_request
from doctorly.models import AuditLog
from doctorly.core.security import require_staff
from doctorly.db.session import get_session
from doctorly.models import Appointment, User
from doctorly.repositories.appointments import AppointmentRepository
from doctorly.repositories.conversations import ConversationRepository
from doctorly.schemas.chat import (
    ConversationDetail,
    StaffReviewDecision,
    StaffReviewRead,
)
from doctorly.schemas.staff import AppointmentStaffUpdate, StaffAppointmentRead
from doctorly.services.appointments import AppointmentManagementService
from doctorly.services.errors import InvalidAppointmentTransitionError

router = APIRouter(prefix="/staff", tags=["staff"])


@router.get("/appointments", response_model=list[StaffAppointmentRead])
def list_appointments(
    flagged_only: bool = False,
    staff: User = Depends(require_staff),
    session: Session = Depends(get_session),
) -> list[Appointment]:
    return AppointmentRepository(session).get_all(flagged_only=flagged_only)


@router.patch(
    "/appointments/{appointment_id}",
    response_model=StaffAppointmentRead,
)
def update_appointment(
    appointment_id: UUID,
    changes: AppointmentStaffUpdate,
    staff: User = Depends(require_staff),
    session: Session = Depends(get_session),
) -> Appointment:
    try:
        appointment = AppointmentManagementService(session).update(
            appointment_id,
            staff,
            changes,
        )
    except InvalidAppointmentTransitionError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The requested appointment status transition is not allowed",
        ) from exc
    if appointment is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Appointment not found",
        )
    return appointment


@router.get(
    "/conversations/review",
    response_model=list[StaffReviewRead],
)
def list_conversations_for_review(
    staff: User = Depends(require_staff),
    session: Session = Depends(get_session),
) -> list[StaffReviewRead]:
    conversations = ConversationRepository(session).list_pending_reviews()
    result: list[StaffReviewRead] = []
    for conversation in conversations:
        last_user_message = next(
            (
                message.content
                for message in reversed(conversation.messages)
                if message.role == "user"
            ),
            None,
        )
        result.append(
            StaffReviewRead(
                conversation_id=conversation.id,
                patient_id=conversation.patient_id,
                title=conversation.title,
                updated_at=conversation.updated_at,
                last_message=last_user_message,
            )
        )
    return result


@router.post(
    "/conversations/{conversation_id}/resume",
    response_model=ConversationDetail,
)
async def resume_booking_review(
    conversation_id: UUID,
    decision: StaffReviewDecision,
    request: Request,
    staff: User = Depends(require_staff),
    session: Session = Depends(get_session),
) -> dict[str, object]:
    conversation = ConversationRepository(session).get_by_id(conversation_id)
    if conversation is None or conversation.review_status != "pending_review":
        raise HTTPException(status_code=404, detail="Pending review not found")

    thread_id = conversation.thread_id
    review_started_at = conversation.updated_at
    session.close()
    config = {"configurable": {"thread_id": str(thread_id)}}
    graph = graph_for_request(request)
    snapshot = await graph.aget_state(config)
    pending_interrupts = [
        item
        for task in snapshot.tasks
        for item in task.interrupts
    ]
    if not pending_interrupts:
        raise HTTPException(
            status_code=409,
            detail="This conversation has no resumable staff review",
        )

    result = await graph.ainvoke(
        Command(resume={"approved": decision.approved}),
        config=config,
    )
    response = result.get("response")
    if not isinstance(response, str):
        raise HTTPException(
            status_code=503,
            detail="The review could not be completed",
        )

    stored_message_id = uuid5(
        conversation_id, f"staff-review:{review_started_at.isoformat()}"
    )
    with Session(bind=session.get_bind()) as write_session:
        repository = ConversationRepository(write_session)
        stored_conversation = repository.get_by_id(conversation_id)
        if stored_conversation is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        existing = repository.get_message_by_id(conversation_id, stored_message_id)
        if existing is None:
            repository.add_assistant_message(
                conversation_id,
                stored_message_id,
                response,
                {
                    "intent": "booking",
                    "review_decision": "approved" if decision.approved else "declined",
                    "appointment_id": result.get("appointment_id"),
                    "retrieved_context": [],
                    "available_slots": [],
                },
            )
        stored_conversation.review_status = "active"
        stored_conversation.updated_at = datetime.now(UTC)
        write_session.add(
            AuditLog(
                actor_user_id=staff.id,
                target_type="conversation",
                target_id=conversation_id,
                action="booking_review",
                details={"approved": decision.approved},
            )
        )
        write_session.commit()
        return {
            "conversation": stored_conversation,
            "messages": stored_conversation.messages,
        }
