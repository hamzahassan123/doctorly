from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from doctorly.models import Conversation, ConversationMessage


class ConversationRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def create(self, patient_id: UUID, title: str | None = None) -> Conversation:
        conversation = Conversation(patient_id=patient_id, title=title)
        self.session.add(conversation)
        self.session.commit()
        self.session.refresh(conversation)
        return conversation

    def list_for_patient(self, patient_id: UUID) -> list[Conversation]:
        return list(
            self.session.scalars(
                select(Conversation)
                .where(Conversation.patient_id == patient_id)
                .order_by(Conversation.updated_at.desc())
            ).all()
        )

    def get_for_patient(
        self, conversation_id: UUID, patient_id: UUID
    ) -> Conversation | None:
        return self.session.scalar(
            select(Conversation)
            .options(selectinload(Conversation.messages))
            .where(
                Conversation.id == conversation_id,
                Conversation.patient_id == patient_id,
            )
        )

    def delete(self, conversation: Conversation) -> None:
        """Delete a conversation; its messages go with it (cascade)."""
        self.session.delete(conversation)
        self.session.commit()

    def get_by_id(self, conversation_id: UUID) -> Conversation | None:
        return self.session.scalar(
            select(Conversation)
            .options(selectinload(Conversation.messages))
            .where(Conversation.id == conversation_id)
        )

    def get_message_by_client_id(
        self, conversation_id: UUID, client_message_id: UUID
    ) -> ConversationMessage | None:
        return self.session.scalar(
            select(ConversationMessage).where(
                ConversationMessage.conversation_id == conversation_id,
                ConversationMessage.client_message_id == client_message_id,
            )
        )

    def get_message_by_id(
        self, conversation_id: UUID, message_id: UUID
    ) -> ConversationMessage | None:
        return self.session.scalar(
            select(ConversationMessage).where(
                ConversationMessage.conversation_id == conversation_id,
                ConversationMessage.id == message_id,
            )
        )

    def add_user_message(
        self,
        conversation_id: UUID,
        client_message_id: UUID,
        content: str,
    ) -> ConversationMessage:
        message = ConversationMessage(
            conversation_id=conversation_id,
            client_message_id=client_message_id,
            role="user",
            content=content,
        )
        self.session.add(message)
        return message

    def add_assistant_message(
        self,
        conversation_id: UUID,
        message_id: UUID,
        content: str,
        metadata_json: dict[str, object],
    ) -> ConversationMessage:
        message = ConversationMessage(
            id=message_id,
            conversation_id=conversation_id,
            role="assistant",
            content=content,
            metadata_json=metadata_json,
        )
        self.session.add(message)
        return message

    def list_pending_reviews(self) -> list[Conversation]:
        return list(
            self.session.scalars(
                select(Conversation)
                .options(selectinload(Conversation.messages))
                .where(Conversation.review_status == "pending_review")
                .order_by(Conversation.updated_at.asc())
            ).all()
        )
