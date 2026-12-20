import asyncio
import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4, uuid5

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.types import Command
from sse_starlette.event import ServerSentEvent
from sse_starlette.sse import EventSourceResponse
from sqlalchemy import or_, update
from sqlalchemy.orm import Session

from doctorly.agents.booking_rules import is_confirmation_only
from doctorly.agents.graph import (
    PROMPT_VERSION,
    format_slot_time,
    patient_support_graph,
)
from doctorly.agents.safety import (
    classify_emergency,
    localized_classifier_caution,
    localized_emergency_response,
)
from doctorly.core.llm import LLMConfigurationError
from doctorly.core.security import require_patient
from doctorly.db.session import get_session
from doctorly.models import Conversation, ConversationMessage, User
from doctorly.repositories.conversations import ConversationRepository
from doctorly.schemas.chat import (
    BookingConfirmationRequest,
    ChatRequest,
    ConversationCreate,
    ConversationDetail,
    ConversationMessageCreate,
    ConversationRead,
)
from doctorly.services.llm_reliability import LLMProviderUnavailable

logger = logging.getLogger(__name__)
router = APIRouter(tags=["chat"])
_TURN_LEASE = timedelta(minutes=5)


def graph_for_request(request: Request):
    return (
        getattr(request.app.state, "patient_support_graph", None)
        or patient_support_graph
    )


def _sse(event: str, payload: dict[str, object]) -> ServerSentEvent:
    return ServerSentEvent(
        event=event,
        data=json.dumps(payload, default=str, ensure_ascii=False),
    )


def _assistant_message_id(conversation_id: UUID, client_message_id: UUID) -> UUID:
    return uuid5(conversation_id, f"assistant:{client_message_id}")


def _message_payload(message: ConversationMessage) -> dict[str, object]:
    return {
        "id": str(message.id),
        "role": message.role,
        "content": message.content,
        "metadata_json": message.metadata_json,
        "created_at": message.created_at.isoformat(),
    }


def _result_from_update(update_data: dict[str, object]) -> dict[str, object] | None:
    for node_output in update_data.values():
        if isinstance(node_output, dict) and isinstance(
            node_output.get("response"), str
        ):
            return node_output
    return None


def _pending_confirmation_slot(conversation: Conversation) -> str | None:
    for message in reversed(conversation.messages):
        if message.role == "assistant":
            metadata = message.metadata_json
            if metadata.get("awaiting_confirmation") is True:
                slot_id = metadata.get("pending_slot_id")
                return slot_id if isinstance(slot_id, str) else None
            return None
    return None


def _output_slots(output: dict[str, object]) -> object:
    """Slot buttons for this reply: the graph's per-turn list when present."""
    if "visible_slots" in output:
        return output["visible_slots"]
    return output.get("available_slots", [])


def _pending_confirmation_slots(conversation: Conversation) -> list[object]:
    for message in reversed(conversation.messages):
        if message.role == "assistant":
            slots = message.metadata_json.get("available_slots")
            return list(slots) if isinstance(slots, list) else []
    return []


def _pending_confirmation_action(conversation: Conversation) -> str:
    for message in reversed(conversation.messages):
        if message.role == "assistant":
            action = message.metadata_json.get("pending_action")
            return action if action in {"cancel", "reschedule"} else "book"
    return "book"


_CONFIRMATION_TEXT = {
    "book": "Confirmed appointment for the selected time.",
    "cancel": "Confirmed cancelling the appointment.",
    "reschedule": "Confirmed moving the appointment to the new time.",
}


def _confirmation_reminder(slots: list[object], action: str = "book") -> str:
    if action == "cancel":
        return (
            "Your cancellation is still waiting. Typed replies can't confirm it: "
            "please press Confirm cancellation, or Keep appointment."
        )
    if action == "reschedule":
        return (
            "Your new time is still waiting. Typed replies can't confirm it: "
            "please press Confirm new time, or Keep current time."
        )
    slot = slots[0] if slots and isinstance(slots[0], dict) else {}
    details = (
        f" for {slot.get('doctor_name')} ({slot.get('specialty')})"
        if slot.get("doctor_name")
        else ""
    )
    return (
        f"Your booking{details} is still waiting. Typed replies can't confirm a "
        "booking: please press the Confirm booking button, or Cancel request to "
        "drop it."
    )


def _confirmation_prompt(value: dict[str, object]) -> dict[str, object] | None:
    """The reply and button state for a pending confirmation interrupt."""
    slot_id = value.get("pending_slot_id")
    if not isinstance(slot_id, str):
        return None
    action = value.get("action") or "book"
    slot = value.get("slot")
    appointment = value.get("appointment")
    if action == "cancel" and isinstance(appointment, dict):
        response = (
            "Please confirm you want to cancel your appointment with "
            f"{appointment.get('doctor_name')} ({appointment.get('specialty')}) on "
            f"{format_slot_time(appointment.get('starts_at'))} (Karachi time). "
            "Nothing changes until you press Confirm cancellation."
        )
        shown_slots: list[object] = []
    elif (
        action == "reschedule"
        and isinstance(slot, dict)
        and isinstance(appointment, dict)
    ):
        response = (
            "Please confirm moving your appointment with "
            f"{appointment.get('doctor_name')} from "
            f"{format_slot_time(appointment.get('starts_at'))} to "
            f"{format_slot_time(slot.get('starts_at'))} with "
            f"{slot.get('doctor_name')} ({slot.get('specialty')}), Karachi time. "
            "Nothing changes until you press Confirm new time."
        )
        shown_slots = []
    elif action == "book" and isinstance(slot, dict):
        response = (
            f"Please confirm this appointment: {slot.get('doctor_name')} "
            f"({slot.get('specialty')}) on "
            f"{format_slot_time(slot.get('starts_at'))} "
            "(Karachi time). Nothing is booked until you press Confirm."
        )
        shown_slots = [slot]
    else:
        return None
    return {
        "intent": "booking",
        "response": response,
        "available_slots": shown_slots,
        "awaiting_confirmation": True,
        "pending_slot_id": slot_id,
        "pending_action": action,
    }


async def _run_graph(
    request: Request,
    conversation: Conversation,
    patient: User,
    client_message_id: UUID,
    message: str,
    *,
    resume: dict[str, object] | None = None,
) -> tuple[dict[str, object] | None, bool]:
    graph = graph_for_request(request)
    request_id = str(uuid4())
    hashed_user_id = hashlib.sha256(str(patient.id).encode("utf-8")).hexdigest()
    config = {
        "configurable": {"thread_id": str(conversation.thread_id)},
        "metadata": {
            "request_id": request_id,
            "conversation_id": str(conversation.id),
            "hashed_user_id": hashed_user_id,
            "prompt_version": PROMPT_VERSION,
        },
    }
    input_state = (
        Command(resume=resume)
        if resume is not None
        else {
            "messages": [HumanMessage(content=message, id=str(client_message_id))],
            "patient_id": patient.id,
            "conversation_id": conversation.id,
        }
    )
    final_output: dict[str, object] | None = None
    interrupted = False
    safety_caution_needed = False
    async for update_data in graph.astream(
        input_state,
        config=config,
        stream_mode="updates",
    ):
        safety_caution_needed = safety_caution_needed or any(
            isinstance(node_output, dict) and node_output.get("safety_caution") is True
            for node_output in update_data.values()
        )
        if await request.is_disconnected():
            return None, False
        if "__interrupt__" in update_data:
            interrupted = True
            interrupt_items = update_data.get("__interrupt__", [])
            for item in (
                interrupt_items if isinstance(interrupt_items, (list, tuple)) else []
            ):
                value = getattr(item, "value", None)
                if (
                    isinstance(value, dict)
                    and value.get("type") == "patient_booking_confirmation"
                ):
                    final_output = _confirmation_prompt(value) or final_output
        final_output = _result_from_update(update_data) or final_output
    if safety_caution_needed and final_output is None:
        final_output = {}
    if final_output is not None and safety_caution_needed:
        final_output["safety_caution"] = True
    return final_output, interrupted


def _acquire_turn(
    session: Session, conversation: Conversation, client_message_id: UUID
) -> bool:
    now = datetime.now(UTC)
    result = session.execute(
        update(Conversation)
        .where(
            Conversation.id == conversation.id,
            Conversation.patient_id == conversation.patient_id,
            or_(
                Conversation.active_turn_until.is_(None),
                Conversation.active_turn_until < now,
            ),
        )
        .values(
            active_turn_id=client_message_id,
            active_turn_until=now + _TURN_LEASE,
        )
    )
    session.commit()
    return result.rowcount == 1


def _release_turn(session: Session, conversation_id: UUID) -> None:
    session.execute(
        update(Conversation)
        .where(Conversation.id == conversation_id)
        .values(active_turn_id=None, active_turn_until=None)
    )
    session.commit()


def _emergency_translator(request: Request) -> object | None:
    return getattr(request.app.state, "emergency_translator", None)


def _pending_review_emergency(
    request: Request,
    session: Session,
    conversation: Conversation,
    patient: User,
    client_message_id: UUID,
    message: str,
) -> tuple[ConversationMessage, dict[str, object]] | None:
    repository = ConversationRepository(session)
    existing_user = repository.get_message_by_client_id(
        conversation.id, client_message_id
    )
    if existing_user is not None and existing_user.content != message:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This message identifier was already used for different content",
        )

    assistant_id = _assistant_message_id(conversation.id, client_message_id)
    existing_assistant = repository.get_message_by_id(conversation.id, assistant_id)
    if existing_assistant is not None:
        return existing_assistant, existing_assistant.metadata_json

    history = [
        HumanMessage(content=item.content)
        if item.role == "user"
        else AIMessage(content=item.content)
        for item in conversation.messages
    ]
    if existing_user is None:
        history.append(HumanMessage(content=message))
    category, classifier_failed = classify_emergency(
        history[-8:],
        classifier=getattr(request.app.state, "emergency_classifier", None),
    )
    if category is None and not classifier_failed:
        return None

    if not _acquire_turn(session, conversation, client_message_id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Another message is being processed for this conversation",
        )
    if existing_user is None:
        repository.add_user_message(conversation.id, client_message_id, message)
    if category is None:
        response_text = localized_classifier_caution(
            history[-8:], translator=_emergency_translator(request)
        )
        result: dict[str, object] = {
            "intent": "clarifying",
            "retrieved_context": [],
            "available_slots": [],
            "safety_caution": True,
        }
    else:
        response_text = localized_emergency_response(
            category, history[-8:], translator=_emergency_translator(request)
        )
        result = {
            "intent": "emergency",
            "category": category,
            "retrieved_context": [],
            "available_slots": [],
        }
    assistant_message = repository.add_assistant_message(
        conversation.id,
        assistant_id,
        response_text,
        result,
    )
    conversation.updated_at = datetime.now(UTC)
    conversation.active_turn_id = None
    conversation.active_turn_until = None
    session.commit()
    session.refresh(assistant_message)
    return assistant_message, result


def _stored_message_stream(
    conversation_id: UUID,
    message: ConversationMessage,
    result: dict[str, object],
) -> EventSourceResponse:
    async def event_generator():
        yield _sse(
            "message",
            {
                "conversation_id": str(conversation_id),
                "message": _message_payload(message),
                "result": result,
            },
        )
        yield _sse("done", {"status": "complete"})

    return EventSourceResponse(event_generator())


async def _stream_message(
    request: Request,
    session: Session,
    conversation: Conversation,
    patient: User,
    client_message_id: UUID,
    message: str,
    *,
    announce_conversation: bool = False,
) -> EventSourceResponse:
    repository = ConversationRepository(session)
    existing_user_message = repository.get_message_by_client_id(
        conversation.id, client_message_id
    )
    if existing_user_message is not None and existing_user_message.content != message:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This message identifier was already used for different content",
        )

    assistant_id = _assistant_message_id(conversation.id, client_message_id)
    if existing_user_message is not None:
        existing_assistant = repository.get_message_by_id(conversation.id, assistant_id)
        if existing_assistant is not None:

            async def replay():
                if announce_conversation:
                    yield _sse(
                        "conversation",
                        {"conversation_id": str(conversation.id)},
                    )
                yield _sse(
                    "message",
                    {
                        "conversation_id": str(conversation.id),
                        "message": _message_payload(existing_assistant),
                        "result": existing_assistant.metadata_json,
                    },
                )
                yield _sse("done", {"status": "complete"})

            return EventSourceResponse(replay())

    pending_slot_id = _pending_confirmation_slot(conversation)
    pending_slots = (
        _pending_confirmation_slots(conversation) if pending_slot_id else []
    )
    pending_action = _pending_confirmation_action(conversation)

    if not _acquire_turn(session, conversation, client_message_id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Another message is being processed for this conversation",
        )

    # Recent patient wording, so a safety notice matches the conversation's
    # language even when this message alone does not show it.
    language_history = [
        HumanMessage(content=item.content)
        for item in conversation.messages[-8:]
        if item.role == "user" and item.client_message_id != client_message_id
    ] + [HumanMessage(content=message)]
    if existing_user_message is None:
        repository.add_user_message(conversation.id, client_message_id, message)
    conversation.updated_at = datetime.now(UTC)
    if not conversation.title:
        conversation.title = message.strip()[:160]
    session.commit()
    conversation_id = conversation.id
    thread_id = conversation.thread_id
    session.close()

    async def event_generator():
        completed = False
        if announce_conversation:
            yield _sse("conversation", {"conversation_id": str(conversation_id)})
        try:
            conversation_for_graph = Conversation(
                id=conversation_id,
                patient_id=patient.id,
                thread_id=thread_id,
            )
            reminder_only = pending_slot_id is not None and is_confirmation_only(
                message
            )
            if reminder_only:
                # A typed "yes" is never booking authorization, but it must not
                # silently discard the pending booking either: keep it open and
                # point the patient at the button. No model call is needed.
                output: dict[str, object] | None = {
                    "intent": "booking",
                    "response": _confirmation_reminder(pending_slots, pending_action),
                    "available_slots": pending_slots,
                    "awaiting_confirmation": True,
                    "pending_slot_id": pending_slot_id,
                    "pending_action": pending_action,
                }
                interrupted = True
            elif pending_slot_id is not None:
                # The pending graph task cannot accept a new message until its
                # booking tool is declined. The new message itself is screened
                # by the graph's safety gate in the run below.
                await _run_graph(
                    request,
                    conversation_for_graph,
                    patient,
                    client_message_id,
                    "",
                    resume={
                        "confirmed": False,
                        "patient_id": str(patient.id),
                        "conversation_id": str(conversation_id),
                        "pending_slot_id": pending_slot_id,
                    },
                )
            if not reminder_only:
                output, interrupted = await _run_graph(
                    request,
                    conversation_for_graph,
                    patient,
                    client_message_id,
                    message,
                )
            if await request.is_disconnected():
                return

            if output is not None:
                response_text = str(output["response"])
                result = {
                    "intent": output.get("intent", "clarifying"),
                    "retrieved_context": output.get("retrieved_context", []),
                    "available_slots": _output_slots(output),
                }
                if output.get("safety_caution") is True:
                    result["safety_caution"] = True
                if "appointment_id" in output:
                    result["appointment_id"] = output["appointment_id"]
                if "awaiting_confirmation" in output:
                    result["awaiting_confirmation"] = output["awaiting_confirmation"]
                if "pending_slot_id" in output:
                    result["pending_slot_id"] = output["pending_slot_id"]
                if output.get("pending_action"):
                    result["pending_action"] = output["pending_action"]
                if output.get("appointment_action"):
                    result["appointment_action"] = output["appointment_action"]
                if interrupted:
                    result["status"] = "awaiting_confirmation"
                if output.get("emergency_category"):
                    result["category"] = output["emergency_category"]
            else:
                raise RuntimeError("The patient-support graph returned no response")

            if output is not None and output.get("safety_caution") is True:
                caution = await asyncio.to_thread(
                    localized_classifier_caution,
                    language_history,
                    _emergency_translator(request),
                )
                response_text = f"{response_text}\n\n{caution}"
                result["safety_caution"] = True

            with Session(bind=session.get_bind()) as write_session:
                write_repository = ConversationRepository(write_session)
                stored_conversation = write_repository.get_by_id(conversation_id)
                if stored_conversation is None:
                    raise RuntimeError("Conversation disappeared during processing")
                prior = write_repository.get_message_by_id(
                    conversation_id, assistant_id
                )
                if prior is None:
                    stored_message = write_repository.add_assistant_message(
                        conversation_id,
                        assistant_id,
                        response_text,
                        result,
                    )
                else:
                    stored_message = prior
                stored_conversation.review_status = (
                    "pending_review"
                    if result.get("status") == "pending_review"
                    else "active"
                )
                stored_conversation.updated_at = datetime.now(UTC)
                stored_conversation.active_turn_id = None
                stored_conversation.active_turn_until = None
                write_session.commit()
                write_session.refresh(stored_message)
                payload = _message_payload(stored_message)

            yield _sse(
                "message",
                {
                    "conversation_id": str(conversation_id),
                    "message": payload,
                    "result": result,
                },
            )
            yield _sse("done", {"status": "complete"})
            completed = True
        except asyncio.CancelledError:
            raise
        except LLMConfigurationError as error:
            logger.warning(
                "Chat provider is not configured",
                extra={"error_type": type(error).__name__},
            )
            yield _sse(
                "error",
                {"detail": "The assistant is not configured. Please contact support."},
            )
        except LLMProviderUnavailable as error:
            logger.warning(
                "Chat provider remained unavailable after retries",
                extra={"error_type": type(error).__name__},
            )
            yield _sse(
                "error",
                {
                    "detail": (
                        "The assistant is temporarily unavailable. Please try again."
                    )
                },
            )
        except Exception as error:
            logger.error(
                "Chat request failed",
                extra={
                    "conversation_id": str(conversation_id),
                    "error_type": type(error).__name__,
                },
            )
            yield _sse(
                "error",
                {"detail": "The assistant could not complete this request."},
            )
        finally:
            if not completed:
                _release_turn(session, conversation_id)

    return EventSourceResponse(event_generator(), send_timeout=45)


@router.post("/conversations", response_model=ConversationRead, status_code=201)
def create_conversation(
    request: ConversationCreate,
    patient: User = Depends(require_patient),
    session: Session = Depends(get_session),
) -> Conversation:
    return ConversationRepository(session).create(patient.id, request.title)


@router.get("/conversations", response_model=list[ConversationRead])
def list_conversations(
    patient: User = Depends(require_patient),
    session: Session = Depends(get_session),
) -> list[Conversation]:
    return ConversationRepository(session).list_for_patient(patient.id)


@router.get(
    "/conversations/{conversation_id}",
    response_model=ConversationDetail,
)
def get_conversation(
    conversation_id: UUID,
    patient: User = Depends(require_patient),
    session: Session = Depends(get_session),
) -> Conversation:
    conversation = ConversationRepository(session).get_for_patient(
        conversation_id, patient.id
    )
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return {
        "conversation": conversation,
        "messages": conversation.messages,
    }


@router.delete("/conversations/{conversation_id}", status_code=204)
async def delete_conversation(
    conversation_id: UUID,
    http_request: Request,
    patient: User = Depends(require_patient),
    session: Session = Depends(get_session),
) -> Response:
    repository = ConversationRepository(session)
    conversation = repository.get_for_patient(conversation_id, patient.id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if conversation.review_status == "pending_review":
        raise HTTPException(
            status_code=409,
            detail="This conversation is waiting for staff review and can't be deleted yet",
        )
    active_until = conversation.active_turn_until
    if active_until is not None:
        if active_until.tzinfo is None:
            active_until = active_until.replace(tzinfo=UTC)
        if active_until > datetime.now(UTC):
            raise HTTPException(
                status_code=409,
                detail="A reply is still being written. Try again in a moment.",
            )
    thread_id = str(conversation.thread_id)
    repository.delete(conversation)

    # The agent's saved state for this conversation lives in the LangGraph
    # checkpointer, keyed by thread id: remove it too. Best effort, since the
    # conversation itself is already gone.
    checkpointer = getattr(graph_for_request(http_request), "checkpointer", None)
    delete_thread = getattr(checkpointer, "adelete_thread", None)
    if delete_thread is not None:
        try:
            await delete_thread(thread_id)
        except Exception as error:
            logger.warning(
                "Could not delete conversation checkpoint",
                extra={"error_type": type(error).__name__},
            )
    return Response(status_code=204)


@router.post("/conversations/{conversation_id}/messages")
async def send_conversation_message(
    conversation_id: UUID,
    request: ConversationMessageCreate,
    http_request: Request,
    patient: User = Depends(require_patient),
    session: Session = Depends(get_session),
) -> EventSourceResponse:
    conversation = ConversationRepository(session).get_for_patient(
        conversation_id, patient.id
    )
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if conversation.review_status == "pending_review":
        stored_reply = _pending_review_emergency(
            http_request,
            session,
            conversation,
            patient,
            request.client_message_id,
            request.message,
        )
        if stored_reply is not None:
            assistant_message, result = stored_reply
            return _stored_message_stream(conversation_id, assistant_message, result)
        raise HTTPException(
            status_code=409,
            detail="This conversation is waiting for staff review",
        )
    return await _stream_message(
        http_request,
        session,
        conversation,
        patient,
        request.client_message_id,
        request.message,
    )


@router.post("/conversations/{conversation_id}/booking-confirmation")
async def confirm_conversation_booking(
    conversation_id: UUID,
    request: BookingConfirmationRequest,
    http_request: Request,
    patient: User = Depends(require_patient),
    session: Session = Depends(get_session),
) -> EventSourceResponse:
    conversation = ConversationRepository(session).get_for_patient(
        conversation_id, patient.id
    )
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    pending_slot_id = _pending_confirmation_slot(conversation)
    if pending_slot_id != str(request.pending_slot_id):
        raise HTTPException(
            status_code=409, detail="This booking confirmation is no longer pending"
        )

    repository = ConversationRepository(session)
    confirmation_text = _CONFIRMATION_TEXT[_pending_confirmation_action(conversation)]
    existing_user = repository.get_message_by_client_id(
        conversation_id, request.client_message_id
    )
    if existing_user is not None and existing_user.content != confirmation_text:
        raise HTTPException(
            status_code=409, detail="This message identifier was already used"
        )
    assistant_id = _assistant_message_id(conversation_id, request.client_message_id)
    if existing_user is not None:
        existing_assistant = repository.get_message_by_id(conversation_id, assistant_id)
        if existing_assistant is not None:
            return _stored_message_stream(
                conversation_id, existing_assistant, existing_assistant.metadata_json
            )
    if not _acquire_turn(session, conversation, request.client_message_id):
        raise HTTPException(
            status_code=409,
            detail="Another message is being processed for this conversation",
        )
    if existing_user is None:
        repository.add_user_message(
            conversation_id,
            request.client_message_id,
            confirmation_text,
        )
    thread_id = conversation.thread_id
    conversation.updated_at = datetime.now(UTC)
    session.commit()
    session.close()

    async def event_generator():
        completed = False
        try:
            conversation_for_graph = Conversation(
                id=conversation_id,
                patient_id=patient.id,
                thread_id=thread_id,
            )
            output, interrupted = await _run_graph(
                http_request,
                conversation_for_graph,
                patient,
                request.client_message_id,
                "",
                resume={
                    "confirmed": True,
                    "patient_id": str(patient.id),
                    "conversation_id": str(conversation_id),
                    "pending_slot_id": str(request.pending_slot_id),
                },
            )
            if interrupted or output is None:
                raise RuntimeError("The confirmed booking did not complete")
            response_text = str(
                output.get("response", "The booking request completed.")
            )
            result: dict[str, object] = {
                "intent": output.get("intent", "booking"),
                "retrieved_context": output.get("retrieved_context", []),
                "available_slots": _output_slots(output),
            }
            for key in (
                "appointment_id",
                "appointment_action",
                "awaiting_confirmation",
                "pending_slot_id",
                "pending_action",
            ):
                if key in output:
                    result[key] = output[key]

            with Session(bind=session.get_bind()) as write_session:
                write_repository = ConversationRepository(write_session)
                stored_conversation = write_repository.get_by_id(conversation_id)
                if stored_conversation is None:
                    raise RuntimeError("Conversation disappeared during processing")
                stored_message = write_repository.add_assistant_message(
                    conversation_id,
                    assistant_id,
                    response_text,
                    result,
                )
                stored_conversation.review_status = "active"
                stored_conversation.updated_at = datetime.now(UTC)
                stored_conversation.active_turn_id = None
                stored_conversation.active_turn_until = None
                write_session.commit()
                write_session.refresh(stored_message)
                payload = _message_payload(stored_message)
            yield _sse(
                "message",
                {
                    "conversation_id": str(conversation_id),
                    "message": payload,
                    "result": result,
                },
            )
            yield _sse("done", {"status": "complete"})
            completed = True
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.error(
                "Booking confirmation failed",
                extra={
                    "conversation_id": str(conversation_id),
                    "error_type": type(error).__name__,
                },
            )
            yield _sse(
                "error",
                {"detail": "The request could not be confirmed. Please try again."},
            )
        finally:
            if not completed:
                _release_turn(session, conversation_id)

    return EventSourceResponse(event_generator(), send_timeout=45)


@router.post("/chat")
async def chat(
    request: ChatRequest,
    http_request: Request,
    patient: User = Depends(require_patient),
    session: Session = Depends(get_session),
) -> EventSourceResponse:
    conversation = ConversationRepository(session).create(patient.id)
    return await _stream_message(
        http_request,
        session,
        conversation,
        patient,
        uuid4(),
        request.message,
        announce_conversation=True,
    )
