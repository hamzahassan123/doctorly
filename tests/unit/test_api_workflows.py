import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from uuid import UUID
import hashlib
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sse_starlette.sse import AppStatus
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from doctorly.core.config import get_settings
from doctorly.core.security import hash_password
from doctorly.db.session import get_session
from doctorly.api.routes import chat as chat_route
from doctorly.main import app
from doctorly.models import (
    Appointment,
    AppointmentStatus,
    AuditLog,
    AvailabilitySlot,
    Base,
    Doctor,
    User,
    UserRole,
)


@pytest.fixture
def api_engine() -> Iterator:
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
def api_client(api_engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[AsyncClient]:
    monkeypatch.setattr(get_settings(), "jwt_secret_key", "test-secret-" + "x" * 40)

    def override_session() -> Iterator[Session]:
        with Session(api_engine, expire_on_commit=False) as session:
            yield session

    app.dependency_overrides[get_session] = override_session
    client = AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    )
    yield client
    app.dependency_overrides.pop(get_session, None)
    asyncio.run(client.aclose())


def add_future_slot(api_engine) -> tuple[UUID, UUID]:
    with Session(api_engine) as session:
        doctor = Doctor(display_name="Dr Test", specialty="Cardiology")
        starts_at = datetime.now(UTC) + timedelta(days=2)
        slot = AvailabilitySlot(
            doctor=doctor,
            starts_at=starts_at,
            ends_at=starts_at + timedelta(minutes=30),
        )
        session.add(slot)
        session.commit()
        return doctor.id, slot.id


def test_patient_auth_booking_ownership_and_staff_access(
    api_client: AsyncClient,
    api_engine,
) -> None:
    async def workflow() -> None:
        AppStatus.should_exit_event = asyncio.Event()
        doctor_id, slot_id = add_future_slot(api_engine)
        doctors = await api_client.get("/doctors")
        slots = await api_client.get("/slots", params={"doctor_id": str(doctor_id)})
        assert doctors.status_code == 200
        assert len(doctors.json()) == 1
        assert slots.status_code == 200
        assert [slot["id"] for slot in slots.json()] == [str(slot_id)]

        registration = await api_client.post(
            "/register",
            json={
                "email": "patient@example.com",
                "password": "secure-test-password-1",
                "full_name": "Test Patient",
            },
        )
        assert registration.status_code == 201
        assert registration.json()["role"] == "patient"
        assert "password_hash" not in registration.json()

        login = await api_client.post(
            "/login",
            json={
                "email": "PATIENT@example.com",
                "password": "secure-test-password-1",
            },
        )
        assert login.status_code == 200
        patient_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        current_user = await api_client.get("/me", headers=patient_headers)
        assert current_user.status_code == 200
        assert current_user.json()["email"] == "patient@example.com"

        booking = await api_client.post(
            "/appointments",
            json={"availability_slot_id": str(slot_id)},
            headers=patient_headers,
        )
        assert booking.status_code == 201
        assert booking.json()["patient_id"] == registration.json()["id"]
        assert booking.json()["status"] == "confirmed"

        own_appointments = await api_client.get(
            "/appointments",
            headers=patient_headers,
        )
        assert own_appointments.status_code == 200
        assert len(own_appointments.json()) == 1

        duplicate_booking = await api_client.post(
            "/appointments",
            json={"availability_slot_id": str(slot_id)},
            headers=patient_headers,
        )
        assert duplicate_booking.status_code == 409

        patient_cannot_view_staff_queue = await api_client.get(
            "/staff/appointments",
            headers=patient_headers,
        )
        assert patient_cannot_view_staff_queue.status_code == 403

        with Session(api_engine) as session:
            staff = User(
                email="staff@example.com",
                password_hash=hash_password("secure-test-password-2"),
                role=UserRole.STAFF,
            )
            session.add(staff)
            session.commit()
            staff_id = staff.id

        staff_login = await api_client.post(
            "/login",
            json={
                "email": "staff@example.com",
                "password": "secure-test-password-2",
            },
        )
        assert staff_login.status_code == 200
        staff_headers = {
            "Authorization": f"Bearer {staff_login.json()['access_token']}"
        }

        staff_appointments = await api_client.get(
            "/staff/appointments",
            headers=staff_headers,
        )
        assert staff_appointments.status_code == 200
        appointment_id = staff_appointments.json()[0]["id"]

        update = await api_client.patch(
            f"/staff/appointments/{appointment_id}",
            json={"is_flagged": True},
            headers=staff_headers,
        )
        assert update.status_code == 200
        assert update.json()["is_flagged"] is True
        assert update.json()["patient_profile"]["user_id"] == registration.json()["id"]

        cancel = await api_client.patch(
            f"/staff/appointments/{appointment_id}",
            json={"status": "cancelled"},
            headers=staff_headers,
        )
        assert cancel.status_code == 200
        assert cancel.json()["status"] == "cancelled"

        invalid_transition = await api_client.patch(
            f"/staff/appointments/{appointment_id}",
            json={"status": "confirmed"},
            headers=staff_headers,
        )
        assert invalid_transition.status_code == 409

        released_slots = await api_client.get(
            "/slots",
            params={"doctor_id": str(doctor_id)},
        )
        assert [slot["id"] for slot in released_slots.json()] == [str(slot_id)]

        with Session(api_engine) as session:
            appointment = session.scalar(select(Appointment))
            assert appointment is not None
            assert appointment.status == AppointmentStatus.CANCELLED
            assert appointment.is_flagged is True
            assert len(session.scalars(select(AuditLog)).all()) == 2

        assert staff_id != UUID(registration.json()["id"])

    asyncio.run(workflow())


def test_registration_cannot_assign_staff_role(api_client: AsyncClient) -> None:
    response = asyncio.run(
        api_client.post(
            "/register",
            json={
                "email": "attacker@example.com",
                "password": "secure-test-password-3",
                "full_name": "Not Staff",
                "role": "staff",
            },
        )
    )

    assert response.status_code == 422


def test_duplicate_registration_and_invalid_password_are_rejected(
    api_client: AsyncClient,
) -> None:
    async def workflow() -> None:
        payload = {
            "email": "duplicate@example.com",
            "password": "secure-test-password-4",
            "full_name": "Duplicate Patient",
        }
        first = await api_client.post("/register", json=payload)
        duplicate = await api_client.post("/register", json=payload)
        invalid_login = await api_client.post(
            "/login",
            json={
                "email": payload["email"],
                "password": "wrong-password",
            },
        )
        assert first.status_code == 201
        assert duplicate.status_code == 409
        assert invalid_login.status_code == 401

    asyncio.run(workflow())


def test_missing_bearer_token_is_rejected(api_client: AsyncClient) -> None:
    async def workflow() -> None:
        appointments = await api_client.get("/appointments")
        chat = await api_client.post(
            "/chat",
            json={"message": "What are visiting hours?"},
        )

        assert appointments.status_code == 401
        assert chat.status_code == 401

    asyncio.run(workflow())


def test_chat_uses_authenticated_patient_id(
    api_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeGraph:
        def __init__(self) -> None:
            self.input_state = None

        async def astream(self, state, **kwargs):
            self.input_state = state
            yield {
                "faq": {
                    "intent": "faq",
                    "response": "Visiting hours are 9 AM to 5 PM.",
                    "retrieved_context": [],
                    "available_slots": [],
                }
            }

    async def workflow() -> None:
        AppStatus.should_exit_event = asyncio.Event()
        registration = await api_client.post(
            "/register",
            json={
                "email": "chat-patient@example.com",
                "password": "secure-test-password-5",
                "full_name": "Chat Patient",
            },
        )
        login = await api_client.post(
            "/login",
            json={
                "email": "chat-patient@example.com",
                "password": "secure-test-password-5",
            },
        )
        assert registration.status_code == 201
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        current_user = await api_client.get("/me", headers=headers)
        assert current_user.status_code == 200

        fake_graph = FakeGraph()
        monkeypatch.setattr(chat_route, "patient_support_graph", fake_graph)
        response = await api_client.post(
            "/chat",
            headers=headers,
            json={"message": "What are visiting hours?"},
        )

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        stream = b"".join([chunk async for chunk in response.aiter_bytes()]).decode()
        assert "event: message" in stream
        assert "Visiting hours are 9 AM to 5 PM." in stream
        assert fake_graph.input_state["patient_id"] == UUID(current_user.json()["id"])

    asyncio.run(workflow())


def test_conversation_messages_persist_replay_and_enforce_ownership(
    api_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeGraph:
        def __init__(self) -> None:
            self.calls = 0
            self.patient_id = None

        async def astream(self, state, **kwargs):
            self.calls += 1
            self.patient_id = state["patient_id"]
            yield {
                "faq": {
                    "intent": "faq",
                    "response": "Visiting hours are 9 AM to 5 PM.",
                    "retrieved_context": [],
                    "available_slots": [],
                }
            }

    async def workflow() -> None:
        AppStatus.should_exit_event = asyncio.Event()

        async def register_and_login(email: str, password: str) -> dict[str, str]:
            registration = await api_client.post(
                "/register",
                json={
                    "email": email,
                    "password": password,
                    "full_name": "Conversation Patient",
                },
            )
            login = await api_client.post(
                "/login",
                json={"email": email, "password": password},
            )
            assert registration.status_code == 201
            assert login.status_code == 200
            return {"Authorization": f"Bearer {login.json()['access_token']}"}

        first_patient_headers = await register_and_login(
            "conversation-one@example.com",
            "secure-test-password-6",
        )
        second_patient_headers = await register_and_login(
            "conversation-two@example.com",
            "secure-test-password-7",
        )
        fake_graph = FakeGraph()
        monkeypatch.setattr(chat_route, "patient_support_graph", fake_graph)

        created = await api_client.post(
            "/conversations",
            headers=first_patient_headers,
            json={},
        )
        assert created.status_code == 201
        conversation_id = created.json()["id"]
        client_message_id = UUID("f1e7a9ce-79db-4fc6-9344-2e234daf46d4")
        payload = {
            "client_message_id": str(client_message_id),
            "message": "What are visiting hours?",
        }

        response = await api_client.post(
            f"/conversations/{conversation_id}/messages",
            headers=first_patient_headers,
            json=payload,
        )
        assert response.status_code == 200
        assert "event: message" in response.text
        assert "Visiting hours are 9 AM to 5 PM." in response.text

        detail = await api_client.get(
            f"/conversations/{conversation_id}",
            headers=first_patient_headers,
        )
        assert detail.status_code == 200
        assert [message["role"] for message in detail.json()["messages"]] == [
            "user",
            "assistant",
        ]
        assert fake_graph.patient_id == UUID(
            (await api_client.get("/me", headers=first_patient_headers)).json()["id"]
        )

        replay = await api_client.post(
            f"/conversations/{conversation_id}/messages",
            headers=first_patient_headers,
            json=payload,
        )
        assert replay.status_code == 200
        assert "event: message" in replay.text
        assert fake_graph.calls == 1

        foreign_read = await api_client.get(
            f"/conversations/{conversation_id}",
            headers=second_patient_headers,
        )
        foreign_write = await api_client.post(
            f"/conversations/{conversation_id}/messages",
            headers=second_patient_headers,
            json={
                "client_message_id": str(UUID("3e4ed45a-851b-463b-a014-19e642587ca4")),
                "message": "Read someone else's conversation",
            },
        )
        assert foreign_read.status_code == 404
        assert foreign_write.status_code == 404

    asyncio.run(workflow())


def test_chat_graph_config_uses_server_request_id_and_hashed_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def workflow() -> None:
        conversation_id = UUID("11111111-1111-1111-1111-111111111111")
        thread_id = UUID("22222222-2222-2222-2222-222222222222")
        patient_id = UUID("33333333-3333-3333-3333-333333333333")
        conversation = SimpleNamespace(
            id=conversation_id,
            thread_id=thread_id,
        )
        patient = SimpleNamespace(id=patient_id)
        captured: dict[str, object] = {}

        class FakeGraph:
            async def astream(self, input_state, *, config, stream_mode):
                captured.update(config)
                yield {"faq_node": {"response": "ok"}}

        request = SimpleNamespace(
            app=SimpleNamespace(
                state=SimpleNamespace(patient_support_graph=FakeGraph())
            ),
            is_disconnected=lambda: asyncio.sleep(0, result=False),
        )

        output, interrupted = await chat_route._run_graph(
            request,
            conversation,
            patient,
            UUID("44444444-4444-4444-4444-444444444444"),
            "private patient text",
        )

        assert output == {"response": "ok"}
        assert interrupted is False
        metadata = captured["metadata"]
        assert metadata["conversation_id"] == str(conversation_id)
        assert (
            metadata["hashed_user_id"]
            == hashlib.sha256(str(patient_id).encode("utf-8")).hexdigest()
        )
        assert UUID(metadata["request_id"])
        assert "private patient text" not in repr(captured)

    asyncio.run(workflow())
