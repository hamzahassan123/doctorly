import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from doctorly.core.config import get_settings
from doctorly.db.session import get_session
from doctorly.main import app
from doctorly.models import Base, Conversation, ConversationMessage
from doctorly.repositories.conversations import ConversationRepository


@pytest.fixture
def engine() -> Iterator:
    engine = create_engine(
        "sqlite+pysqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    yield engine
    Base.metadata.drop_all(engine)
    engine.dispose()


@pytest.fixture
def client(engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[AsyncClient]:
    monkeypatch.setattr(get_settings(), "jwt_secret_key", "test-secret-" + "x" * 40)

    def override_session() -> Iterator[Session]:
        with Session(engine, expire_on_commit=False) as session:
            yield session

    app.dependency_overrides[get_session] = override_session
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")
    yield client
    app.dependency_overrides.pop(get_session, None)
    asyncio.run(client.aclose())


class RecordingCheckpointer:
    def __init__(self) -> None:
        self.deleted: list[str] = []

    async def adelete_thread(self, thread_id: str) -> None:
        self.deleted.append(thread_id)


class GraphWithCheckpointer:
    def __init__(self) -> None:
        self.checkpointer = RecordingCheckpointer()


async def _patient_headers(client: AsyncClient, email: str) -> dict[str, str]:
    password = "secure-test-password-1"
    registered = await client.post(
        "/register",
        json={"email": email, "password": password, "full_name": "Test Patient"},
    )
    assert registered.status_code == 201
    login = await client.post("/login", json={"email": email, "password": password})
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


def _add_messages(engine, conversation_id) -> None:
    with Session(engine) as session:
        repository = ConversationRepository(session)
        repository.add_user_message(conversation_id, uuid4(), "Hello")
        repository.add_assistant_message(conversation_id, uuid4(), "Hi there", {})
        session.commit()


def test_patient_deletes_own_conversation_with_messages_and_checkpoint(
    client: AsyncClient, engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph = GraphWithCheckpointer()
    monkeypatch.setattr(app.state, "patient_support_graph", graph, raising=False)

    async def run() -> None:
        owner = await _patient_headers(client, "owner@example.com")
        other = await _patient_headers(client, "other@example.com")
        created = await client.post("/conversations", headers=owner, json={})
        conversation_id = created.json()["id"]
        _add_messages(engine, UUID(conversation_id))

        # Another patient can't see or delete it.
        assert (
            await client.delete(f"/conversations/{conversation_id}", headers=other)
        ).status_code == 404

        response = await client.delete(f"/conversations/{conversation_id}", headers=owner)
        assert response.status_code == 204
        assert response.content == b""
        assert (
            await client.get(f"/conversations/{conversation_id}", headers=owner)
        ).status_code == 404
        assert (await client.get("/conversations", headers=owner)).json() == []
        assert (
            await client.delete(f"/conversations/{conversation_id}", headers=owner)
        ).status_code == 404

    asyncio.run(run())
    with Session(engine) as session:
        assert session.scalar(select(func.count()).select_from(Conversation)) == 0
        assert session.scalar(select(func.count()).select_from(ConversationMessage)) == 0
    assert len(graph.checkpointer.deleted) == 1


def test_delete_is_refused_while_a_reply_is_in_progress_or_under_review(
    client: AsyncClient, engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        app.state, "patient_support_graph", GraphWithCheckpointer(), raising=False
    )

    async def run() -> None:
        headers = await _patient_headers(client, "busy@example.com")
        busy = (await client.post("/conversations", headers=headers, json={})).json()["id"]
        review = (await client.post("/conversations", headers=headers, json={})).json()["id"]
        with Session(engine) as session:
            session.get(Conversation, UUID(busy)).active_turn_until = (
                datetime.now(UTC) + timedelta(minutes=2)
            )
            session.get(Conversation, UUID(review)).review_status = "pending_review"
            session.commit()

        assert (
            await client.delete(f"/conversations/{busy}", headers=headers)
        ).status_code == 409
        assert (
            await client.delete(f"/conversations/{review}", headers=headers)
        ).status_code == 409

    asyncio.run(run())


def test_delete_requires_sign_in(client: AsyncClient) -> None:
    async def run() -> int:
        return (await client.delete(f"/conversations/{uuid4()}")).status_code

    assert asyncio.run(run()) == 401
