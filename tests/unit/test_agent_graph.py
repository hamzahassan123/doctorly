from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from doctorly.agents import nodes as agent_nodes
from doctorly.agents.graph import build_patient_support_graph
from doctorly.agents.safety import is_emergency, mentions_symptom_or_pain
from doctorly.core.config import get_settings
from doctorly.schemas.agent import BookingPreferences, RouteDecision


def test_is_emergency_detects_english_roman_urdu_and_urdu() -> None:
    assert is_emergency("I have severe chest pain")
    assert is_emergency("saans nahi aa rahi")
    assert is_emergency("seene mein dard ho raha hai")
    assert is_emergency("سینے میں درد ہو رہا ہے")
    assert is_emergency("شدید خون بہہ رہا ہے")


def test_emergency_appointment_without_symptoms_is_not_emergency() -> None:
    assert not is_emergency("I need an emergency appointment")
    assert not mentions_symptom_or_pain("I need an emergency appointment")


def test_low_confidence_symptoms_route_to_emergency() -> None:
    assert mentions_symptom_or_pain("I have a mild headache")
    assert not is_emergency("I have a mild headache")


class FakeRouter:
    def __init__(self, decision: RouteDecision | None = None) -> None:
        self.decision = decision
        self.calls = 0

    def invoke(self, messages):
        self.calls += 1
        assert isinstance(messages[-1], HumanMessage)
        if self.decision is None:
            raise AssertionError("Emergency input must bypass the router")
        return self.decision


def test_emergency_query_bypasses_router_and_uses_fixed_response() -> None:
    response_text = get_settings().emergency_response_template
    router = FakeRouter()
    graph = build_patient_support_graph(router_model=router)

    result = graph.invoke(
        {
            "messages": [HumanMessage(content="I have severe chest pain")],
            "patient_id": uuid4(),
        }
    )

    assert router.calls == 0
    assert result["intent"] == "emergency"
    assert result["response"] == response_text
    assert "Emergency Department" in result["response"]
    assert "Rescue 1122" in result["response"]
    assert "Edhi 115" in result["response"]
    assert "Do not wait" in result["response"]


def test_faq_query_routes_to_retrieved_context_only() -> None:
    router = FakeRouter(RouteDecision(intent="faq", confidence=0.95))
    expected_title = "Appointment cancellation policy"
    expected_content = "Patients may cancel up to 12 hours before the appointment."

    class FakeRetrieval:
        def search_faq(self, query, *, limit, max_distance):
            assert query == "How can I cancel?"
            assert limit == 3
            assert max_distance == get_settings().faq_max_cosine_distance
            return [
                SimpleNamespace(
                    title=expected_title,
                    content=expected_content,
                    source="hospital_kb.json",
                )
            ]

    graph = build_patient_support_graph(
        router_model=router,
        session_factory=lambda: nullcontext(object()),
        retrieval_factory=lambda _session: FakeRetrieval(),
    )

    result = graph.invoke(
        {
            "messages": [HumanMessage(content="How can I cancel?")],
            "patient_id": uuid4(),
        }
    )

    assert router.calls == 1
    assert result["intent"] == "faq"
    assert expected_title in result["response"]
    assert expected_content in result["response"]
    assert "I can help with that" not in result["response"]
    assert result["retrieved_context"] == [
        {
            "title": expected_title,
            "content": expected_content,
            "source": "hospital_kb.json",
        }
    ]


def test_low_confidence_non_medical_query_routes_to_clarification() -> None:
    router = FakeRouter(RouteDecision(intent="faq", confidence=0.4))
    graph = build_patient_support_graph(router_model=router)

    result = graph.invoke(
        {
            "messages": [HumanMessage(content="Can you do the thing?")],
            "patient_id": uuid4(),
        }
    )

    assert result["intent"] == "clarifying"
    assert result["response"] == "Could you please rephrase your question?"


def test_low_confidence_symptom_query_routes_to_emergency() -> None:
    router = FakeRouter(RouteDecision(intent="faq", confidence=0.4))
    graph = build_patient_support_graph(router_model=router)

    result = graph.invoke(
        {
            "messages": [HumanMessage(content="I have a headache")],
            "patient_id": uuid4(),
        }
    )

    assert result["intent"] == "emergency"
    assert "Emergency Department" in result["response"]


def test_booking_requires_explicit_confirmation_before_booking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slot = {
        "id": str(uuid4()),
        "doctor_id": str(uuid4()),
        "doctor_name": "Dr Test",
        "specialty": "Cardiology",
        "starts_at": datetime.now(UTC).isoformat(),
        "ends_at": (datetime.now(UTC) + timedelta(minutes=30)).isoformat(),
    }
    patient_id = uuid4()
    conversation_id = uuid4()
    booked: list[dict[str, object]] = []

    class FakeSession:
        def get(self, model, item_id):
            assert item_id == patient_id
            return object()

    class FakeBookingService:
        def __init__(self, _session) -> None:
            pass

        def book(self, _patient, slot_id, *, booking_request_id):
            booked.append(
                {"slot_id": slot_id, "booking_request_id": booking_request_id}
            )
            return SimpleNamespace(
                id=uuid4(),
                availability_slot=SimpleNamespace(
                    starts_at=datetime.now(UTC) + timedelta(days=2)
                ),
            )

    monkeypatch.setattr(agent_nodes, "BookingService", FakeBookingService)
    booking_node = agent_nodes.make_booking_node(
        session_factory=lambda: nullcontext(FakeSession())
    )
    selected = booking_node(
        {
            "messages": [HumanMessage(content="option 1")],
            "patient_id": patient_id,
            "conversation_id": conversation_id,
            "booking_slots": [slot],
            "booking_preferences": {},
        }
    )

    assert selected["awaiting_confirmation"] is True
    assert selected["pending_booking_slot"] == slot
    assert booked == []

    confirmed = booking_node(
        {
            "messages": [HumanMessage(content="confirm booking")],
            "patient_id": patient_id,
            "conversation_id": conversation_id,
            "booking_slots": [slot],
            "pending_booking_slot": slot,
            "booking_preferences": {},
        }
    )

    assert len(booked) == 1
    assert booked[0]["slot_id"] == UUID(slot["id"])
    assert confirmed["intent"] == "booking"
    assert confirmed["appointment_id"]


def test_staff_review_interrupt_resumes_and_books_only_after_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patient_id = uuid4()
    conversation_id = uuid4()
    thread_id = str(uuid4())
    starts_at = datetime.now(UTC) + timedelta(days=2)
    slot = SimpleNamespace(
        id=uuid4(),
        doctor_id=uuid4(),
        starts_at=starts_at,
        ends_at=starts_at + timedelta(minutes=30),
        doctor=SimpleNamespace(display_name="Dr Test", specialty="Cardiology"),
    )
    bookings: list[UUID] = []

    class FakeBookingParser:
        def invoke(self, _messages):
            return BookingPreferences(
                specialty="Cardiology",
                needs_staff_review=True,
            )

    class FakeLLM:
        def with_structured_output(self, _schema):
            return FakeBookingParser()

    class FakeDoctorRepository:
        def __init__(self, _session) -> None:
            pass

        def list_active(self):
            return [slot.doctor]

    class FakeAppointmentRepository:
        def __init__(self, _session) -> None:
            pass

        def get_available_slots(self, **_filters):
            return [slot]

    class FakeBookingService:
        def __init__(self, _session) -> None:
            pass

        def book(self, _patient, slot_id, *, booking_request_id):
            assert slot_id == slot.id
            assert booking_request_id
            bookings.append(slot_id)
            return SimpleNamespace(
                id=uuid4(),
                availability_slot=SimpleNamespace(starts_at=starts_at),
            )

    class FakeSession:
        def get(self, _model, _item_id):
            return object()

    monkeypatch.setattr(agent_nodes, "get_llm", lambda: FakeLLM())
    monkeypatch.setattr(agent_nodes, "DoctorRepository", FakeDoctorRepository)
    monkeypatch.setattr(
        agent_nodes, "AppointmentRepository", FakeAppointmentRepository
    )
    monkeypatch.setattr(agent_nodes, "BookingService", FakeBookingService)

    graph = build_patient_support_graph(
        session_factory=lambda: nullcontext(FakeSession()),
        router_model=FakeRouter(RouteDecision(intent="booking", confidence=0.99)),
        checkpointer=MemorySaver(),
    )
    config = {"configurable": {"thread_id": thread_id}}
    result = graph.invoke(
        {
            "messages": [
                HumanMessage(content="Find a cardiologist and ask staff to review")
            ],
            "patient_id": patient_id,
            "conversation_id": conversation_id,
        },
        config=config,
    )
    assert result["available_slots"][0]["id"] == str(slot.id)
    assert bookings == []

    selected = graph.invoke(
        {"messages": [HumanMessage(content="option 1")]},
        config=config,
    )
    assert selected["awaiting_confirmation"] is True
    assert bookings == []

    interrupted = graph.invoke(
        {"messages": [HumanMessage(content="confirm booking")]},
        config=config,
    )
    assert interrupted["__interrupt__"]
    assert bookings == []

    approved = graph.invoke(Command(resume={"approved": True}), config=config)
    assert approved["appointment_id"]
    assert bookings == [slot.id]
