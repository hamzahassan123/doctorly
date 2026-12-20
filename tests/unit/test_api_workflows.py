import asyncio
import hashlib
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import MemorySaver
from sse_starlette.sse import AppStatus
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from doctorly.agents import tools as agent_tools
from doctorly.agents.graph import build_patient_support_graph
from doctorly.api.routes import chat as chat_route
from doctorly.core.config import get_settings
from doctorly.core.security import hash_password
from doctorly.db.session import get_session
from doctorly.main import app
from doctorly.models import (
    Appointment,
    AppointmentStatus,
    AuditLog,
    AvailabilitySlot,
    Base,
    Conversation,
    Doctor,
    User,
    UserMemory,
    UserRole,
)
from doctorly.repositories.conversations import ConversationRepository
from doctorly.services.booking import BookingService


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
        _, second_slot_id = add_future_slot(api_engine)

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

        second_booking = await api_client.post(
            "/appointments",
            json={"availability_slot_id": str(second_slot_id)},
            headers=patient_headers,
        )
        assert second_booking.status_code == 201

        own_appointments = await api_client.get(
            "/appointments",
            headers=patient_headers,
        )
        assert own_appointments.status_code == 200
        assert len(own_appointments.json()) == 2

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
        appointment_id = booking.json()["id"]

        update = await api_client.patch(
            f"/staff/appointments/{appointment_id}",
            json={"is_flagged": True},
            headers=staff_headers,
        )
        assert update.status_code == 200
        assert update.json()["is_flagged"] is True
        assert update.json()["flag_reason"] == "staff_manual"
        assert update.json()["patient_profile"]["user_id"] == registration.json()["id"]

        flagged_appointments = await api_client.get(
            "/staff/appointments",
            params={"flagged_only": "true"},
            headers=staff_headers,
        )
        assert flagged_appointments.status_code == 200
        assert [item["id"] for item in flagged_appointments.json()] == [appointment_id]

        clear_flag = await api_client.patch(
            f"/staff/appointments/{appointment_id}",
            json={"is_flagged": False},
            headers=staff_headers,
        )
        assert clear_flag.status_code == 200
        assert clear_flag.json()["is_flagged"] is False
        assert clear_flag.json()["flag_reason"] is None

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
            assert appointment.is_flagged is False
            assert appointment.flag_reason is None
            clear_audit = session.scalar(
                select(AuditLog).where(AuditLog.action == "staff_flag_cleared")
            )
            assert clear_audit is not None
            assert clear_audit.actor_user_id == staff_id
            assert clear_audit.details["flag_reason"] == "staff_manual"
            assert len(session.scalars(select(AuditLog)).all()) == 3

        assert staff_id != UUID(registration.json()["id"])

    asyncio.run(workflow())


def test_direct_bookings_flag_the_third_booking_within_24_hours(
    api_client: AsyncClient,
    api_engine,
) -> None:
    async def workflow() -> None:
        registration = await api_client.post(
            "/register",
            json={
                "email": "repeat-bookings@example.com",
                "password": "secure-test-password-11",
                "full_name": "Repeat Bookings",
            },
        )
        login = await api_client.post(
            "/login",
            json={
                "email": "repeat-bookings@example.com",
                "password": "secure-test-password-11",
            },
        )
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        results = []
        for _ in range(3):
            _, slot_id = add_future_slot(api_engine)
            response = await api_client.post(
                "/appointments",
                json={"availability_slot_id": str(slot_id)},
                headers=headers,
            )
            assert response.status_code == 201
            results.append(response.json())

        assert registration.status_code == 201
        assert [item["is_flagged"] for item in results] == [False, False, True]
        assert results[2]["flag_reason"] == "multiple_bookings_24h"

    asyncio.run(workflow())


@pytest.mark.parametrize(
    ("prior_age", "expected_flagged"),
    [
        (timedelta(hours=24), True),
        (timedelta(hours=24, seconds=1), False),
    ],
)
def test_booking_rule_uses_inclusive_24_hour_boundary(
    api_client: AsyncClient,
    api_engine,
    monkeypatch: pytest.MonkeyPatch,
    prior_age: timedelta,
    expected_flagged: bool,
) -> None:
    from doctorly.services import booking as booking_service_module

    fixed_now = datetime(2026, 12, 15, 12, tzinfo=UTC)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is not None else fixed_now.replace(tzinfo=None)

    monkeypatch.setattr(booking_service_module, "datetime", FrozenDateTime)

    async def workflow() -> None:
        registration = await api_client.post(
            "/register",
            json={
                "email": "boundary-bookings@example.com",
                "password": "secure-test-password-12",
                "full_name": "Boundary Bookings",
            },
        )
        login = await api_client.post(
            "/login",
            json={
                "email": "boundary-bookings@example.com",
                "password": "secure-test-password-12",
            },
        )
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        historical_slots = [add_future_slot(api_engine)[1] for _ in range(2)]
        _, new_slot_id = add_future_slot(api_engine)
        created_at = fixed_now - prior_age
        with Session(api_engine) as session:
            for slot_id in historical_slots:
                session.add(
                    Appointment(
                        patient_id=UUID(registration.json()["id"]),
                        availability_slot_id=slot_id,
                        status=AppointmentStatus.CANCELLED,
                        created_at=created_at,
                        updated_at=created_at,
                    )
                )
            session.commit()

        response = await api_client.post(
            "/appointments",
            json={"availability_slot_id": str(new_slot_id)},
            headers=headers,
        )

        assert response.status_code == 201
        assert response.json()["is_flagged"] is expected_flagged

    asyncio.run(workflow())


def test_emergency_chat_booking_is_flagged_and_replay_does_not_change_flag(
    api_client: AsyncClient,
    api_engine,
) -> None:
    async def workflow() -> None:
        registration = await api_client.post(
            "/register",
            json={
                "email": "emergency-booking@example.com",
                "password": "secure-test-password-13",
                "full_name": "Emergency Booking",
            },
        )
        assert registration.status_code == 201
        _, slot_id = add_future_slot(api_engine)
        request_id = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")

        with Session(api_engine) as session:
            patient = session.get(User, UUID(registration.json()["id"]))
            assert patient is not None
            first = BookingService(session).book(
                patient,
                slot_id,
                booking_request_id=request_id,
                emergency_safety_fired=True,
            )
            assert first.is_flagged is True
            assert first.flag_reason == "emergency_safety_check"

            replay = BookingService(session).book(
                patient,
                slot_id,
                booking_request_id=request_id,
                emergency_safety_fired=False,
            )
            assert replay.id == first.id
            assert replay.is_flagged is True
            assert replay.flag_reason == "emergency_safety_check"

    asyncio.run(workflow())


def test_repeated_booking_request_does_not_reflag_existing_appointment(
    api_client: AsyncClient,
    api_engine,
) -> None:
    async def workflow() -> None:
        registration = await api_client.post(
            "/register",
            json={
                "email": "replay-booking@example.com",
                "password": "secure-test-password-14",
                "full_name": "Replay Booking",
            },
        )
        assert registration.status_code == 201
        _, slot_id = add_future_slot(api_engine)
        request_id = UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")

        with Session(api_engine) as session:
            patient = session.get(User, UUID(registration.json()["id"]))
            assert patient is not None
            first = BookingService(session).book(
                patient,
                slot_id,
                booking_request_id=request_id,
            )
            assert first.is_flagged is False
            assert first.flag_reason is None

            replay = BookingService(session).book(
                patient,
                slot_id,
                booking_request_id=request_id,
                emergency_safety_fired=True,
            )
            assert replay.id == first.id
            assert replay.is_flagged is False
            assert replay.flag_reason is None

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


def test_preferences_are_patient_scoped_for_list_and_delete(
    api_client: AsyncClient,
    api_engine,
) -> None:
    async def workflow() -> None:
        first_registration = await api_client.post(
            "/register",
            json={
                "email": "memory-first@example.com",
                "password": "secure-test-password-1",
                "full_name": "Memory First",
            },
        )
        second_registration = await api_client.post(
            "/register",
            json={
                "email": "memory-second@example.com",
                "password": "secure-test-password-2",
                "full_name": "Memory Second",
            },
        )
        assert first_registration.status_code == 201
        assert second_registration.status_code == 201

        first_login = await api_client.post(
            "/login",
            json={
                "email": "memory-first@example.com",
                "password": "secure-test-password-1",
            },
        )
        second_login = await api_client.post(
            "/login",
            json={
                "email": "memory-second@example.com",
                "password": "secure-test-password-2",
            },
        )
        first_headers = {
            "Authorization": f"Bearer {first_login.json()['access_token']}"
        }
        second_headers = {
            "Authorization": f"Bearer {second_login.json()['access_token']}"
        }

        first_patient_id = UUID(
            (await api_client.get("/me", headers=first_headers)).json()["id"]
        )

        with Session(api_engine) as session:
            session.add(
                UserMemory(
                    patient_id=first_patient_id,
                    key="preferred_language",
                    value="English",
                )
            )
            session.commit()

        first_list = await api_client.get("/preferences", headers=first_headers)
        second_list = await api_client.get("/preferences", headers=second_headers)
        assert first_list.status_code == 200
        assert first_list.json() == {"preferred_language": "English"}
        assert second_list.status_code == 200
        assert second_list.json() == {}

        first_one_delete = await api_client.delete(
            "/preferences/preferred_language", headers=first_headers
        )
        assert first_one_delete.status_code == 204

        second_one_delete = await api_client.delete(
            "/preferences/preferred_language", headers=second_headers
        )
        assert second_one_delete.status_code == 404

        with Session(api_engine) as session:
            session.add(
                UserMemory(
                    patient_id=first_patient_id,
                    key="preferred_time_of_day",
                    value="morning",
                )
            )
            session.commit()

        second_all_delete = await api_client.delete(
            "/preferences", headers=second_headers
        )
        assert second_all_delete.status_code == 204

        first_after_delete = await api_client.get("/preferences", headers=first_headers)
        assert first_after_delete.json() == {"preferred_time_of_day": "morning"}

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
            yield {"safety_gate": {"safety_caution": True}}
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
        assert "Safety check was unavailable" in stream
        # An English message gets the caution in English only.
        assert "حفاظتی جانچ دستیاب نہیں تھی" not in stream
        assert fake_graph.input_state["patient_id"] == UUID(current_user.json()["id"])

    asyncio.run(workflow())


def test_classifier_failure_returns_fixed_safety_reply_with_caution(
    api_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeClassifier:
        calls = 0

        def invoke(self, _messages):
            self.calls += 1
            raise RuntimeError("simulated classifier outage")

    class FakeAgentModel:
        def bind_tools(self, _tools):
            return self

        def invoke(self, _messages):
            return AIMessage(content="Could you clarify your request?")

    async def workflow() -> None:
        AppStatus.should_exit_event = asyncio.Event()
        registration = await api_client.post(
            "/register",
            json={
                "email": "safety-fallback-patient@example.com",
                "password": "secure-test-password-9",
                "full_name": "Safety Fallback Patient",
            },
        )
        login = await api_client.post(
            "/login",
            json={
                "email": "safety-fallback-patient@example.com",
                "password": "secure-test-password-9",
            },
        )
        assert registration.status_code == 201
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        classifier = FakeClassifier()
        graph = build_patient_support_graph(
            agent_model=FakeAgentModel(), emergency_classifier=classifier
        )
        monkeypatch.setattr(app.state, "patient_support_graph", graph, raising=False)
        response = await api_client.post(
            "/chat",
            headers=headers,
            json={"message": "I have a headache"},
        )

        assert response.status_code == 200
        assert classifier.calls == 1
        # A classifier outage on a symptom message adds the caution notice to
        # the normal reply; it does not turn the turn into an emergency reply.
        assert "Could you clarify your request?" in response.text
        assert "Your message may describe an emergency" not in response.text
        assert "Safety check was unavailable" in response.text
        assert "حفاظتی جانچ دستیاب نہیں تھی" not in response.text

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


def test_pending_review_emergency_reply_is_persisted_without_resuming_review(
    api_client: AsyncClient,
    api_engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeEmergencyClassifier:
        def __init__(self) -> None:
            self.calls = 0

        def invoke(self, messages):
            self.calls += 1
            assert "I feel like I might do something dangerous" in messages[-1].content
            return {"is_emergency": True, "category": "self_harm"}

    async def workflow() -> None:
        AppStatus.should_exit_event = asyncio.Event()
        classifier = FakeEmergencyClassifier()
        monkeypatch.setattr(
            app.state, "emergency_classifier", classifier, raising=False
        )
        registration = await api_client.post(
            "/register",
            json={
                "email": "pending-review-patient@example.com",
                "password": "secure-test-password-8",
                "full_name": "Pending Review Patient",
            },
        )
        login = await api_client.post(
            "/login",
            json={
                "email": "pending-review-patient@example.com",
                "password": "secure-test-password-8",
            },
        )
        assert registration.status_code == 201
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        created = await api_client.post("/conversations", headers=headers, json={})
        conversation_id = UUID(created.json()["id"])
        with Session(api_engine) as session:
            conversation = session.get(Conversation, conversation_id)
            assert conversation is not None
            conversation.review_status = "pending_review"
            session.commit()

        client_message_id = UUID("d73437e6-2720-4210-a281-2dd84344d7b4")
        response = await api_client.post(
            f"/conversations/{conversation_id}/messages",
            headers=headers,
            json={
                "client_message_id": str(client_message_id),
                "message": "I feel like I might do something dangerous",
            },
        )

        assert response.status_code == 200
        assert "You deserve support" in response.text
        # The patient wrote in English, so the reply is English only.
        assert "آپ مدد اور توجہ کے مستحق ہیں" not in response.text
        assert (
            "Please tell someone you trust how you are feeling right now."
            in response.text
        )
        assert (
            "براہِ کرم ابھی کسی قابلِ اعتماد شخص کو بتائیں کہ آپ کیسا محسوس کر رہے ہیں۔"
            not in response.text
        )
        assert (
            "Your appointment or booking can wait until you are safe."
            not in response.text
        )
        assert "051-111-555-911" in response.text
        assert classifier.calls == 1

        detail = await api_client.get(
            f"/conversations/{conversation_id}", headers=headers
        )
        assert detail.status_code == 200
        assert detail.json()["conversation"]["review_status"] == "pending_review"
        saved = detail.json()["messages"]
        assert [item["role"] for item in saved] == ["user", "assistant"]
        assert saved[-1]["metadata_json"]["intent"] == "emergency"
        assert saved[-1]["metadata_json"]["category"] == "self_harm"
        data_line = next(
            line.removeprefix("data: ")
            for line in response.text.splitlines()
            if line.startswith("data: ")
        )
        assert json.loads(data_line)["message"]["content"] == saved[-1]["content"]

        replay = await api_client.post(
            f"/conversations/{conversation_id}/messages",
            headers=headers,
            json={
                "client_message_id": str(client_message_id),
                "message": "I feel like I might do something dangerous",
            },
        )
        assert replay.status_code == 200
        assert classifier.calls == 1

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


def test_typed_change_during_pending_confirmation_screens_then_discards_booking(
    api_client: AsyncClient,
    api_engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from doctorly.schemas.agent import EmergencyDecision

    events: list[str] = []
    bookings: list[UUID] = []

    class FakeClassifier:
        def invoke(self, _messages):
            events.append("safety")
            return EmergencyDecision(is_emergency=False, category=None)

    class FakeModel:
        def __init__(self):
            self.responses = [
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "find_slots",
                            "args": {"specialty": "Cardiology"},
                            "id": "find-first",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessage(content="Choose one of these available times."),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "set_patient_details",
                            "args": {
                                "full_name": "Pending Booking Patient",
                                "phone_number": "0300 1234567",
                            },
                            "id": "details",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "find_slots",
                            "args": {
                                "start_date": "2026-12-21",
                                "end_date": "2026-12-27",
                            },
                            "id": "find-next-week",
                            "type": "tool_call",
                        }
                    ],
                ),
                AIMessage(content="I checked for options next week."),
            ]

        def bind_tools(self, _tools):
            return self

        def invoke(self, _messages):
            events.append("model")
            return self.responses.pop(0)

    class FakeBookingService:
        def __init__(self, _session):
            pass

        def book(
            self,
            _patient,
            requested_slot_id,
            *,
            booking_request_id,
            emergency_safety_fired,
        ):
            bookings.append(requested_slot_id)
            return SimpleNamespace(
                id=UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
                availability_slot=SimpleNamespace(starts_at=datetime.now(UTC)),
            )

    async def workflow() -> None:
        AppStatus.should_exit_event = asyncio.Event()
        doctor_id, _slot_id = add_future_slot(api_engine)
        response = await api_client.post(
            "/register",
            json={
                "email": "pending-booking@example.com",
                "password": "secure-test-password-10",
                "full_name": "Pending Booking Patient",
            },
        )
        login = await api_client.post(
            "/login",
            json={
                "email": "pending-booking@example.com",
                "password": "secure-test-password-10",
            },
        )
        assert response.status_code == 201
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        conversation_response = await api_client.post(
            "/conversations", headers=headers, json={}
        )
        conversation_id = conversation_response.json()["id"]

        monkeypatch.setattr(
            agent_tools,
            "SessionLocal",
            lambda: Session(api_engine, expire_on_commit=False),
        )
        monkeypatch.setattr(agent_tools, "BookingService", FakeBookingService)
        model = FakeModel()
        classifier = FakeClassifier()
        graph = build_patient_support_graph(
            agent_model=model,
            emergency_classifier=classifier,
            checkpointer=MemorySaver(),
        )
        monkeypatch.setattr(app.state, "patient_support_graph", graph, raising=False)
        monkeypatch.setattr(
            app.state, "emergency_classifier", classifier, raising=False
        )

        first = await api_client.post(
            f"/conversations/{conversation_id}/messages",
            headers=headers,
            json={
                "client_message_id": "10000000-0000-0000-0000-000000000001",
                "message": "Find a cardiologist",
            },
        )
        assert first.status_code == 200
        selected_slot = json.loads(
            next(
                line[6:]
                for line in first.text.splitlines()
                if line.startswith("data: ")
            )
        )["result"]["available_slots"][0]
        assert selected_slot["doctor_id"] == str(doctor_id)
        assert events == ["model", "model"]  # no classifier call for a booking request

        picked = await api_client.post(
            f"/conversations/{conversation_id}/messages",
            headers=headers,
            json={
                "client_message_id": "10000000-0000-0000-0000-000000000002",
                "message": "option 1",
            },
        )
        assert picked.status_code == 200
        # Selection is resolved without the model; details are requested first.
        assert "full name" in picked.text
        assert "awaiting_confirmation\": true" not in picked.text
        assert events == ["model", "model"]

        detailed = await api_client.post(
            f"/conversations/{conversation_id}/messages",
            headers=headers,
            json={
                "client_message_id": "10000000-0000-0000-0000-000000000004",
                "message": "Pending Booking Patient, 0300 1234567",
            },
        )
        assert detailed.status_code == 200
        picked_payload = json.loads(
            next(
                line[6:]
                for line in detailed.text.splitlines()
                if line.startswith("data: ")
            )
        )
        assert picked_payload["result"]["awaiting_confirmation"] is True
        assert picked_payload["result"]["pending_slot_id"] == selected_slot["id"]
        assert bookings == []

        # A typed "yes" neither books nor discards: the button stays pending.
        events.clear()
        typed_yes = await api_client.post(
            f"/conversations/{conversation_id}/messages",
            headers=headers,
            json={
                "client_message_id": "10000000-0000-0000-0000-000000000005",
                "message": "yes",
            },
        )
        assert typed_yes.status_code == 200
        yes_payload = json.loads(
            next(
                line[6:]
                for line in typed_yes.text.splitlines()
                if line.startswith("data: ")
            )
        )
        assert yes_payload["result"]["awaiting_confirmation"] is True
        assert yes_payload["result"]["pending_slot_id"] == selected_slot["id"]
        assert "Confirm booking button" in yes_payload["message"]["content"]
        assert events == []
        assert bookings == []

        changed = await api_client.post(
            f"/conversations/{conversation_id}/messages",
            headers=headers,
            json={
                "client_message_id": "10000000-0000-0000-0000-000000000003",
                "message": "anything next week instead?",
            },
        )
        assert changed.status_code == 200
        assert "I checked for options next week." in changed.text
        assert bookings == []
        # An ordinary message is not sent to the LLM safety classifier.
        assert "safety" not in events
        assert "Safety check was unavailable" not in changed.text

    asyncio.run(workflow())


def test_booking_confirmation_endpoint_resumes_only_matching_pending_slot(
    api_client: AsyncClient,
    api_engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def workflow() -> None:
        AppStatus.should_exit_event = asyncio.Event()
        registration = await api_client.post(
            "/register",
            json={
                "email": "confirmation-patient@example.com",
                "password": "secure-test-password-11",
                "full_name": "Confirmation Patient",
            },
        )
        login = await api_client.post(
            "/login",
            json={
                "email": "confirmation-patient@example.com",
                "password": "secure-test-password-11",
            },
        )
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        created = await api_client.post("/conversations", headers=headers, json={})
        conversation_id = UUID(created.json()["id"])
        pending_slot_id = uuid4()
        with Session(api_engine) as session:
            conversation = session.get(Conversation, conversation_id)
            assert conversation is not None
            ConversationRepository(session).add_assistant_message(
                conversation_id,
                uuid4(),
                "Please confirm this appointment.",
                {
                    "intent": "booking",
                    "awaiting_confirmation": True,
                    "pending_slot_id": str(pending_slot_id),
                    "available_slots": [{"id": str(pending_slot_id)}],
                },
            )
            session.commit()

        captured: dict[str, object] = {}

        class FakeGraph:
            async def astream(self, input_state, *, config, stream_mode):
                captured["input"] = input_state
                yield {
                    "finish": {
                        "intent": "booking",
                        "response": "Your appointment is confirmed.",
                        "appointment_id": "appointment-test-id",
                        "available_slots": [],
                        "retrieved_context": [],
                    }
                }

        monkeypatch.setattr(
            app.state, "patient_support_graph", FakeGraph(), raising=False
        )
        wrong_slot = await api_client.post(
            f"/conversations/{conversation_id}/booking-confirmation",
            headers=headers,
            json={
                "client_message_id": "10000000-0000-0000-0000-000000000004",
                "pending_slot_id": str(uuid4()),
            },
        )
        assert wrong_slot.status_code == 409

        confirmed = await api_client.post(
            f"/conversations/{conversation_id}/booking-confirmation",
            headers=headers,
            json={
                "client_message_id": "10000000-0000-0000-0000-000000000005",
                "pending_slot_id": str(pending_slot_id),
            },
        )
        assert confirmed.status_code == 200
        assert "Your appointment is confirmed." in confirmed.text
        resume = captured["input"].resume
        assert resume["confirmed"] is True
        assert resume["patient_id"] == registration.json()["id"]
        assert resume["conversation_id"] == str(conversation_id)
        assert resume["pending_slot_id"] == str(pending_slot_id)

    asyncio.run(workflow())
