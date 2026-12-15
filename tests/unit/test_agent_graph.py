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
from doctorly.agents.safety import (
    classify_emergency,
    emergency_response,
    is_emergency,
    mentions_symptom_or_pain,
)
from doctorly.core.config import get_settings
from doctorly.schemas.agent import BookingPreferences, EmergencyDecision, RouteDecision


def test_is_emergency_detects_english_roman_urdu_and_urdu() -> None:
    assert is_emergency("I have severe chest pain")
    assert is_emergency("saans nahi aa rahi")
    assert is_emergency("seene mein dard ho raha hai")
    assert is_emergency("سینے میں درد ہو رہا ہے")
    assert is_emergency("شدید خون بہہ رہا ہے")
    assert is_emergency("I think I'm having a heart attack")
    assert is_emergency("I took an overdose")
    assert is_emergency("my child swallowed poison")
    assert is_emergency("I want to kill myself")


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


class FakeEmergencyClassifier:
    def __init__(self, decision=None, error: Exception | None = None) -> None:
        self.decision = decision or EmergencyDecision(is_emergency=False, category=None)
        self.error = error
        self.calls: list[list[object]] = []

    def invoke(self, messages):
        self.calls.append(messages)
        if self.error is not None:
            raise self.error
        return self.decision


def test_rule_match_skips_classifier_and_uses_fixed_response() -> None:
    response_text = emergency_response("breathing")
    router = FakeRouter()
    classifier = FakeEmergencyClassifier()
    graph = build_patient_support_graph(
        router_model=router, emergency_classifier=classifier
    )

    result = graph.invoke(
        {
            "booking_active": True,
            "booking_slots": [{"id": "saved-slot"}],
            "pending_booking_slot": {"id": "saved-slot"},
            "messages": [HumanMessage(content="I have severe chest pain")],
            "patient_id": uuid4(),
        }
    )

    assert router.calls == 0
    assert classifier.calls == []
    assert result["intent"] == "emergency"
    assert result["booking_active"] is True
    assert result["booking_slots"] == [{"id": "saved-slot"}]
    assert result["pending_booking_slot"] == {"id": "saved-slot"}
    assert result["response"] == response_text
    assert "051-111-555-911" in result["response"]
    assert "Rescue 1122" in result["response"]
    assert "Edhi 115" in result["response"]
    assert "can wait until you are safe" in result["response"]


def test_self_harm_reply_has_supportive_text_without_booking_wait() -> None:
    response = emergency_response("self_harm")

    assert "Please tell someone you trust how you are feeling right now." in response
    assert "براہِ کرم ابھی کسی قابلِ اعتماد شخص کو بتائیں کہ آپ کیسا محسوس کر رہے ہیں۔" in response
    assert "Bara-e-karam abhi kisi bharosemand shakhs ko batayen" in response
    assert "Your appointment or booking can wait until you are safe." not in response
    assert "آپ محفوظ ہوں تو ملاقات یا بکنگ بعد میں کی جا سکتی ہے۔" not in response


def test_classifier_only_emergency_bypasses_booking_and_router() -> None:
    classifier = FakeEmergencyClassifier(
        EmergencyDecision(is_emergency=True, category="overdose")
    )
    graph = build_patient_support_graph(
        router_model=FakeRouter(), emergency_classifier=classifier
    )
    booking_state = {
        "booking_active": True,
        "booking_slots": [{"id": "existing-slot"}],
        "pending_booking_slot": {"id": "existing-slot"},
    }

    result = graph.invoke(
        {
            **booking_state,
            "messages": [HumanMessage(content="I took too much medicine")],
            "patient_id": uuid4(),
        }
    )

    assert len(classifier.calls) == 1
    assert result["intent"] == "emergency"
    assert "overdose emergency" in result["response"]
    assert result["booking_active"] is True
    assert result["booking_slots"] == booking_state["booking_slots"]
    assert result["pending_booking_slot"] == booking_state["pending_booking_slot"]


@pytest.mark.parametrize(
    "text", ["1", "2", "option 2", "first", "2nd", "confirm booking", "yes"]
)
def test_classifier_skips_slot_and_confirmation_messages(text: str) -> None:
    classifier = FakeEmergencyClassifier(
        EmergencyDecision(is_emergency=True, category="general")
    )
    category, failed = classify_emergency([HumanMessage(content=text)], classifier)

    assert category is None
    assert failed is False
    assert classifier.calls == []


def test_classifier_failure_marks_caution_and_continues_normal_routing() -> None:
    router = FakeRouter(RouteDecision(intent="faq", confidence=0.95))
    classifier = FakeEmergencyClassifier(error=RuntimeError("provider unavailable"))
    graph = build_patient_support_graph(
        router_model=router,
        emergency_classifier=classifier,
        session_factory=lambda: nullcontext(object()),
        retrieval_factory=lambda _session: SimpleNamespace(
            search_faq=lambda *_args, **_kwargs: []
        ),
    )

    result = graph.invoke(
        {
            "messages": [HumanMessage(content="What are visiting hours?")],
            "patient_id": uuid4(),
        }
    )

    assert len(classifier.calls) == 1
    assert router.calls == 1
    assert result["intent"] == "faq"
    assert result["safety_caution"] is True


def test_option_one_still_selects_booking_slot_after_emergency() -> None:
    classifier = FakeEmergencyClassifier()
    graph = build_patient_support_graph(
        router_model=FakeRouter(),
        emergency_classifier=classifier,
        checkpointer=MemorySaver(),
    )
    config = {"configurable": {"thread_id": str(uuid4())}}
    slot = {
        "id": str(uuid4()),
        "doctor_name": "Dr Test",
        "specialty": "Cardiology",
        "starts_at": "2026-12-17T10:00:00+05:00",
    }

    emergency = graph.invoke(
        {
            "messages": [HumanMessage(content="I have severe chest pain")],
            "patient_id": uuid4(),
            "booking_active": True,
            "booking_slots": [slot],
            "booking_preferences": {},
        },
        config=config,
    )
    selected = graph.invoke(
        {"messages": [HumanMessage(content="option 1")]},
        config=config,
    )

    assert emergency["intent"] == "emergency"
    assert selected["intent"] == "booking"
    assert selected["awaiting_confirmation"] is True
    assert selected["pending_booking_slot"] == slot
    assert classifier.calls == []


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
        emergency_classifier=FakeEmergencyClassifier(),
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
    graph = build_patient_support_graph(
        router_model=router,
        emergency_classifier=FakeEmergencyClassifier(),
    )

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
    graph = build_patient_support_graph(
        router_model=router,
        emergency_classifier=FakeEmergencyClassifier(),
    )

    result = graph.invoke(
        {
            "messages": [HumanMessage(content="I have a headache")],
            "patient_id": uuid4(),
        }
    )

    assert result["intent"] == "emergency"
    assert "emergency department" in result["response"].lower()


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
    monkeypatch.setattr(agent_nodes, "AppointmentRepository", FakeAppointmentRepository)
    monkeypatch.setattr(agent_nodes, "BookingService", FakeBookingService)

    graph = build_patient_support_graph(
        session_factory=lambda: nullcontext(FakeSession()),
        router_model=FakeRouter(RouteDecision(intent="booking", confidence=0.99)),
        emergency_classifier=FakeEmergencyClassifier(),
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
