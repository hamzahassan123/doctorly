"""Cancel, reschedule and list appointments: REST API and chat agent.

The agent tests run the real tools against an in-memory SQLite database;
only the language model is scripted.
"""

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from doctorly.agents import tools as agent_tools
from doctorly.agents.graph import (
    KEPT_APPOINTMENT_RESPONSE,
    build_patient_support_graph,
)
from doctorly.api.routes.chat import _confirmation_prompt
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
    Doctor,
    PatientProfile,
    User,
    UserRole,
)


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


def add_patient(engine, email: str = "patient@example.com") -> UUID:
    with Session(engine) as session:
        user = User(
            email=email,
            password_hash=hash_password("secure-test-password-1"),
            role=UserRole.PATIENT,
        )
        user.patient_profile = PatientProfile(
            full_name="Test Patient", phone_number="03001234567"
        )
        session.add(user)
        session.commit()
        return user.id


def add_slots(
    engine, count: int, *, specialty: str = "Cardiology", name: str = "Dr Heart"
) -> list[UUID]:
    with Session(engine) as session:
        doctor = Doctor(display_name=name, specialty=specialty)
        start = datetime.now(UTC) + timedelta(days=3)
        slots = [
            AvailabilitySlot(
                doctor=doctor,
                starts_at=start + timedelta(hours=index),
                ends_at=start + timedelta(hours=index, minutes=30),
            )
            for index in range(count)
        ]
        session.add_all(slots)
        session.commit()
        return [slot.id for slot in slots]


def add_appointment(engine, patient_id: UUID, slot_id: UUID) -> UUID:
    with Session(engine) as session:
        appointment = Appointment(
            patient_id=patient_id,
            availability_slot_id=slot_id,
            status=AppointmentStatus.CONFIRMED,
        )
        session.add(appointment)
        session.commit()
        return appointment.id


def appointment_status(engine, appointment_id: UUID) -> AppointmentStatus:
    with Session(engine) as session:
        return session.get(Appointment, appointment_id).status


# --- REST API --------------------------------------------------------------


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


async def login(client: AsyncClient, email: str) -> dict[str, str]:
    response = await client.post(
        "/login", json={"email": email, "password": "secure-test-password-1"}
    )
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_patient_can_list_cancel_and_reschedule_over_the_api(client, engine) -> None:
    patient_id = add_patient(engine)
    add_patient(engine, "other@example.com")
    first, second, third = add_slots(engine, 3)
    booked = add_appointment(engine, patient_id, first)
    to_cancel = add_appointment(engine, patient_id, second)

    async def workflow() -> None:
        headers = await login(client, "patient@example.com")
        other_headers = await login(client, "other@example.com")

        listing = await client.get(
            "/appointments",
            params={"status": "confirmed", "when": "upcoming"},
            headers=headers,
        )
        assert listing.status_code == 200
        rows = listing.json()
        assert [row["id"] for row in rows] == [str(booked), str(to_cancel)]
        assert rows[0]["availability_slot"]["doctor"]["display_name"] == "Dr Heart"

        # Another patient cannot see or change this appointment.
        foreign = await client.post(
            f"/appointments/{to_cancel}/cancel", headers=other_headers
        )
        assert foreign.status_code == 404

        cancelled = await client.post(f"/appointments/{to_cancel}/cancel", headers=headers)
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"
        repeat = await client.post(f"/appointments/{to_cancel}/cancel", headers=headers)
        assert repeat.status_code == 200

        confirmed_only = await client.get(
            "/appointments", params={"status": "confirmed"}, headers=headers
        )
        assert [row["id"] for row in confirmed_only.json()] == [str(booked)]

        # The freed slot can be booked again; the cancelled one cannot be moved.
        blocked = await client.post(
            f"/appointments/{to_cancel}/reschedule",
            json={"availability_slot_id": str(third)},
            headers=headers,
        )
        assert blocked.status_code == 409

        moved = await client.post(
            f"/appointments/{booked}/reschedule",
            json={"availability_slot_id": str(second)},
            headers=headers,
        )
        assert moved.status_code == 200, moved.text
        assert moved.json()["availability_slot_id"] == str(second)
        assert moved.json()["status"] == "confirmed"

        taken = await client.post(
            f"/appointments/{moved.json()['id']}/reschedule",
            json={"availability_slot_id": str(second)},
            headers=headers,
        )
        assert taken.status_code == 409

        slots = await client.get("/slots")
        assert str(first) in {slot["id"] for slot in slots.json()}

    asyncio.run(workflow())

    assert appointment_status(engine, booked) == AppointmentStatus.CANCELLED
    with Session(engine) as session:
        actions = set(session.scalars(select(AuditLog.action)).all())
    assert {"patient_cancelled", "patient_rescheduled", "patient_rescheduled_from"} <= actions


# --- chat agent -------------------------------------------------------------


class ScriptedModel:
    def __init__(self, *responses: AIMessage) -> None:
        self.responses = list(responses)
        self.calls: list[list[object]] = []

    def bind_tools(self, _tools):
        return self

    def invoke(self, messages):
        self.calls.append(messages)
        return self.responses.pop(0)


class QuietClassifier:
    def invoke(self, _messages):
        raise AssertionError("ordinary appointment requests must not need the classifier")


def call(name: str, args: dict[str, object]) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[
            {"name": name, "args": args, "id": f"call-{uuid4().hex[:8]}", "type": "tool_call"}
        ],
    )


@pytest.fixture
def agent_db(engine, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        agent_tools,
        "SessionLocal",
        sessionmaker(bind=engine, autoflush=False, expire_on_commit=False),
    )
    return engine


def run_turn(graph, config, patient_id: UUID, conversation_id: UUID, text: str):
    return graph.invoke(
        {
            "messages": [HumanMessage(content=text)],
            "patient_id": patient_id,
            "conversation_id": conversation_id,
        },
        config=config,
    )


def resume(graph, config, patient_id, conversation_id, pending_id: str, confirmed: bool):
    return graph.invoke(
        Command(
            resume={
                "confirmed": confirmed,
                "patient_id": str(patient_id),
                "conversation_id": str(conversation_id),
                "pending_slot_id": pending_id,
            }
        ),
        config=config,
    )


def interrupt_value(result) -> dict[str, object]:
    assert "__interrupt__" in result, repr(result)
    return result["__interrupt__"][0].value


def test_agent_cancels_only_after_confirmation(agent_db) -> None:
    patient_id = add_patient(agent_db)
    (slot_id,) = add_slots(agent_db, 1)
    appointment_id = add_appointment(agent_db, patient_id, slot_id)
    conversation_id = uuid4()
    model = ScriptedModel(
        call("get_my_appointments", {}),
        call("cancel_appointment", {"appointment_id": str(appointment_id)}),
    )
    graph = build_patient_support_graph(
        agent_model=model, emergency_classifier=QuietClassifier(), checkpointer=MemorySaver()
    )
    config = {"configurable": {"thread_id": str(conversation_id)}}

    pending = run_turn(
        graph, config, patient_id, conversation_id, "please cancel my appointment with Dr Heart"
    )
    value = interrupt_value(pending)
    assert value["action"] == "cancel"
    assert value["pending_slot_id"] == str(slot_id)
    assert appointment_status(agent_db, appointment_id) == AppointmentStatus.CONFIRMED

    prompt = _confirmation_prompt(value)
    assert prompt is not None and prompt["pending_action"] == "cancel"
    assert "Confirm cancellation" in prompt["response"]
    assert prompt["available_slots"] == []

    done = resume(graph, config, patient_id, conversation_id, str(slot_id), True)
    assert appointment_status(agent_db, appointment_id) == AppointmentStatus.CANCELLED
    assert done["appointment_action"] == "cancelled"
    assert "is cancelled" in done["response"]


def test_declined_cancellation_keeps_the_appointment(agent_db) -> None:
    patient_id = add_patient(agent_db)
    (slot_id,) = add_slots(agent_db, 1)
    appointment_id = add_appointment(agent_db, patient_id, slot_id)
    conversation_id = uuid4()
    model = ScriptedModel(
        call("cancel_appointment", {"appointment_id": str(appointment_id)}),
    )
    graph = build_patient_support_graph(
        agent_model=model, emergency_classifier=QuietClassifier(), checkpointer=MemorySaver()
    )
    config = {"configurable": {"thread_id": str(conversation_id)}}

    run_turn(graph, config, patient_id, conversation_id, "cancel my appointment")
    declined = resume(graph, config, patient_id, conversation_id, str(slot_id), False)
    assert declined["response"] == KEPT_APPOINTMENT_RESPONSE

    # The chat UI's "Keep appointment" button sends a cancel phrase next.
    follow_up = run_turn(graph, config, patient_id, conversation_id, "never mind")
    assert follow_up["response"] == KEPT_APPOINTMENT_RESPONSE
    assert len(model.calls) == 1
    assert appointment_status(agent_db, appointment_id) == AppointmentStatus.CONFIRMED


def test_agent_reschedules_to_a_chosen_option(agent_db) -> None:
    patient_id = add_patient(agent_db)
    original, _option_one, option_two = add_slots(agent_db, 3)
    add_slots(agent_db, 2, specialty="Dermatology", name="Dr Skin")
    appointment_id = add_appointment(agent_db, patient_id, original)
    conversation_id = uuid4()
    model = ScriptedModel(
        call("get_my_appointments", {}),
        call("start_reschedule", {"appointment_id": str(appointment_id)}),
        call("find_slots", {"specialty": "Cardiology"}),
        AIMessage(content="Here are new times. Reply with an option number."),
    )
    graph = build_patient_support_graph(
        agent_model=model, emergency_classifier=QuietClassifier(), checkpointer=MemorySaver()
    )
    config = {"configurable": {"thread_id": str(conversation_id)}}

    offered = run_turn(
        graph, config, patient_id, conversation_id, "move my cardiology appointment to another time"
    )
    assert [slot["id"] for slot in offered["visible_slots"]] == [
        str(_option_one),
        str(option_two),
    ]
    assert offered["reschedule_target"]["id"] == str(appointment_id)

    # A typed option number goes straight to the confirmation, without the model.
    pending = run_turn(graph, config, patient_id, conversation_id, "2")
    value = interrupt_value(pending)
    assert value["action"] == "reschedule"
    assert value["pending_slot_id"] == str(option_two)
    assert len(model.calls) == 4
    assert appointment_status(agent_db, appointment_id) == AppointmentStatus.CONFIRMED

    done = resume(graph, config, patient_id, conversation_id, str(option_two), True)
    assert done["appointment_action"] == "rescheduled"
    assert "moved to" in done["response"]
    assert appointment_status(agent_db, appointment_id) == AppointmentStatus.CANCELLED
    with Session(agent_db) as session:
        replacement = session.get(Appointment, UUID(done["appointment_id"]))
        assert replacement.availability_slot_id == option_two
        assert replacement.status == AppointmentStatus.CONFIRMED
    assert done.get("reschedule_target") is None


def test_agent_cannot_touch_another_patients_appointment(agent_db) -> None:
    patient_id = add_patient(agent_db)
    other_id = add_patient(agent_db, "other@example.com")
    (slot_id,) = add_slots(agent_db, 1)
    foreign = add_appointment(agent_db, other_id, slot_id)
    conversation_id = uuid4()
    model = ScriptedModel(
        call("cancel_appointment", {"appointment_id": str(foreign)}),
        AIMessage(content="I couldn't find that appointment."),
    )
    graph = build_patient_support_graph(
        agent_model=model, emergency_classifier=QuietClassifier(), checkpointer=MemorySaver()
    )
    config = {"configurable": {"thread_id": str(conversation_id)}}

    result = run_turn(graph, config, patient_id, conversation_id, "cancel my appointment")

    assert "__interrupt__" not in result
    tool_results = [m for m in result["messages"] if isinstance(m, ToolMessage)]
    assert "appointment_not_found" in str(tool_results[-1].content)
    assert appointment_status(agent_db, foreign) == AppointmentStatus.CONFIRMED


def test_cancel_phrase_with_nothing_in_progress_reaches_the_agent(agent_db) -> None:
    patient_id = add_patient(agent_db)
    model = ScriptedModel(AIMessage(content="You have no upcoming appointments."))
    graph = build_patient_support_graph(
        agent_model=model, emergency_classifier=QuietClassifier()
    )

    result = graph.invoke(
        {
            "messages": [HumanMessage(content="cancel my booking")],
            "patient_id": patient_id,
            "conversation_id": uuid4(),
        }
    )

    assert len(model.calls) == 1
    assert result["response"] == "You have no upcoming appointments."


def test_upcoming_appointments_exclude_cancelled_and_are_numbered(agent_db) -> None:
    patient_id = add_patient(agent_db)
    first, second = add_slots(agent_db, 2)
    kept = add_appointment(agent_db, patient_id, first)
    dropped = add_appointment(agent_db, patient_id, second)
    with Session(agent_db) as session:
        session.get(Appointment, dropped).status = AppointmentStatus.CANCELLED
        session.commit()
    model = ScriptedModel(
        call("get_my_appointments", {}),
        AIMessage(content="You have one upcoming appointment."),
    )
    graph = build_patient_support_graph(
        agent_model=model, emergency_classifier=QuietClassifier()
    )

    result = graph.invoke(
        {
            "messages": [HumanMessage(content="what are my upcoming appointments?")],
            "patient_id": patient_id,
            "conversation_id": uuid4(),
        }
    )

    assert [row["id"] for row in result["my_appointments"]] == [str(kept)]
    assert result["my_appointments"][0]["option"] == "1"
    assert result["my_appointments"][0]["doctor_name"] == "Dr Heart"


def test_chat_endpoints_cancel_with_the_confirm_button(
    client, agent_db, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sse_starlette.sse import AppStatus

    patient_id = add_patient(agent_db)
    (slot_id,) = add_slots(agent_db, 1)
    appointment_id = add_appointment(agent_db, patient_id, slot_id)
    model = ScriptedModel(
        call("get_my_appointments", {}),
        call("cancel_appointment", {"appointment_id": str(appointment_id)}),
    )
    graph = build_patient_support_graph(
        agent_model=model, emergency_classifier=QuietClassifier(), checkpointer=MemorySaver()
    )
    monkeypatch.setattr(app.state, "patient_support_graph", graph, raising=False)

    async def workflow() -> None:
        AppStatus.should_exit_event = asyncio.Event()
        headers = await login(client, "patient@example.com")
        created = await client.post("/conversations", headers=headers, json={})
        conversation_id = created.json()["id"]

        asked = await client.post(
            f"/conversations/{conversation_id}/messages",
            headers=headers,
            json={"client_message_id": str(uuid4()), "message": "cancel my appointment"},
        )
        assert asked.status_code == 200
        assert '"pending_action": "cancel"' in asked.text
        assert "Confirm cancellation" in asked.text
        assert appointment_status(agent_db, appointment_id) == AppointmentStatus.CONFIRMED

        confirmed = await client.post(
            f"/conversations/{conversation_id}/booking-confirmation",
            headers=headers,
            json={"client_message_id": str(uuid4()), "pending_slot_id": str(slot_id)},
        )
        assert confirmed.status_code == 200
        assert '"appointment_action": "cancelled"' in confirmed.text

        history = await client.get(f"/conversations/{conversation_id}", headers=headers)
        contents = [message["content"] for message in history.json()["messages"]]
        assert "Confirmed cancelling the appointment." in contents

    asyncio.run(workflow())
    assert appointment_status(agent_db, appointment_id) == AppointmentStatus.CANCELLED
