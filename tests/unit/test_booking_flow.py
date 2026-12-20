"""Regression tests for the booking-assistant issues reported in chat testing."""

from contextlib import nullcontext
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import MemorySaver

from doctorly.agents import tools as agent_tools
from doctorly.agents.booking_rules import (
    is_cancel_request,
    is_confirmation_only,
    match_specialties,
    normalize_phone,
    slot_selection_index,
    specialty_key,
    suggest_specialties,
)
from doctorly.agents.graph import CANCELLED_RESPONSE, build_patient_support_graph
from doctorly.agents.safety import classify_emergency
from doctorly.models import UserRole

DETAILS = {"full_name": "Test Patient", "phone_number": "03001234567"}


class CountingClassifier:
    def __init__(self) -> None:
        self.calls = 0

    def invoke(self, _messages):
        self.calls += 1
        raise RuntimeError("classifier must not be called for this message")


class FakeModel:
    def __init__(self, *responses: AIMessage) -> None:
        self.responses = list(responses)
        self.calls: list[list[object]] = []

    def bind_tools(self, _tools):
        return self

    def invoke(self, messages):
        self.calls.append(messages)
        return self.responses.pop(0)


def tool_call(name: str, args: dict[str, object], call_id: str) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": call_id, "type": "tool_call"}],
    )


def make_slots(specialty: str, count: int) -> list[dict[str, str]]:
    start = datetime.now(ZoneInfo("Asia/Karachi")) + timedelta(days=1)
    return [
        {
            "option": str(index),
            "id": str(uuid4()),
            "doctor_id": str(uuid4()),
            "doctor_name": f"Dr {specialty} {index}",
            "specialty": specialty,
            "starts_at": (start + timedelta(hours=index)).isoformat(),
            "ends_at": (start + timedelta(hours=index, minutes=30)).isoformat(),
        }
        for index in range(1, count + 1)
    ]


def state(text: str, **values: object) -> dict[str, object]:
    return {
        "messages": [HumanMessage(content=text)],
        "patient_id": uuid4(),
        "conversation_id": uuid4(),
        **values,
    }


# --- deterministic rules -------------------------------------------------


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("book skin specialist", "dermatolog"),
        ("I need a dermatologist", "dermatolog"),
        ("Dermatology", "dermatolog"),
        ("cardiologist please", "cardiolog"),
        ("Cardiology", "cardiolog"),
        ("my child needs a cardiologist", "cardiolog"),
        ("early morning please", None),
        ("what are visiting hours", None),
    ],
)
def test_specialty_key(text: str, key: str | None) -> None:
    assert specialty_key(text) == key


def test_specialty_matching_never_crosses_specialties() -> None:
    assert match_specialties("dermatologist", ["Cardiology"]) == []
    assert match_specialties("skin specialist", ["Cardiology", "Dermatology"]) == [
        "Dermatology"
    ]
    assert match_specialties("Cardiology", ["Cardiology", "Dermatology"]) == [
        "Cardiology"
    ]


CATALOG = ["Cardiology", "Dermatology", "General Medicine", "Orthopedics", "Pediatrics"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("heat specialist", ["Cardiology"]),
        ("hart doctor", ["Cardiology"]),
        ("dermotologist", ["Dermatology"]),
        ("cardiolgist", []),  # the "cardio" stem already resolves it
        ("pediatrican", []),  # the "pediatric" stem already resolves it
        ("skn specialist", []),  # too short to guess safely
        ("visiting hours", []),
        ("early morning please", []),
        ("dermatologist", []),  # resolves already; not a typo
    ],
)
def test_suggest_specialties_for_typos(text: str, expected: list[str]) -> None:
    assert suggest_specialties(text, CATALOG) == expected


def test_suggestions_only_name_specialties_in_the_catalog() -> None:
    assert suggest_specialties("heat specialist", ["Dermatology"]) == []


def test_typo_specialty_asks_did_you_mean(monkeypatch) -> None:
    def no_repository(_session):
        raise AssertionError("slots must not be fetched before the patient confirms")

    monkeypatch.setattr(agent_tools, "_active_specialties", lambda: CATALOG)
    monkeypatch.setattr(agent_tools, "AppointmentRepository", no_repository)
    model = FakeModel(
        tool_call("find_slots", {"specialty": "heat specialist"}, "c1"),
        AIMessage(content="Did you mean a heart specialist (Cardiology)?"),
    )
    graph = build_patient_support_graph(
        agent_model=model, emergency_classifier=CountingClassifier()
    )

    result = graph.invoke(state("I need a heat specialist"))

    tool_result = next(m for m in result["messages"] if isinstance(m, ToolMessage))
    assert '"did_you_mean": ["Cardiology"]' in tool_result.content
    assert "Do not say the specialty is unavailable" in tool_result.content
    assert result.get("specialty_request") is None
    assert result["available_slots"] == []


def test_model_maps_typo_to_catalog_name_and_searches(monkeypatch) -> None:
    """Hybrid flow: the model sees the catalog, maps "heat specialist" to
    Cardiology itself, and the tool accepts it without a mismatch."""
    captured: dict[str, object] = {}

    class FakeAppointments:
        def __init__(self, _session):
            pass

        def get_available_slots(self, **filters):
            captured.update(filters)
            return []

    monkeypatch.setattr(agent_tools, "_active_specialties", lambda: CATALOG)
    monkeypatch.setattr(agent_tools, "SessionLocal", lambda: nullcontext(object()))
    monkeypatch.setattr(agent_tools, "AppointmentRepository", FakeAppointments)
    model = FakeModel(
        tool_call("find_slots", {"specialty": "Cardiology"}, "c1"),
        AIMessage(content="I found no free times for a heart specialist (Cardiology)."),
    )
    graph = build_patient_support_graph(
        agent_model=model, emergency_classifier=CountingClassifier()
    )

    result = graph.invoke(state("I need a heat specialist"))

    system_prompt = model.calls[0][0].content
    assert '"available_specialties": ["Cardiology", "Dermatology"' in system_prompt
    assert captured["specialty"] == "Cardiology"
    tool_result = next(m for m in result["messages"] if isinstance(m, ToolMessage))
    assert "specialty_mismatch" not in tool_result.content
    assert "specialty_unavailable" not in tool_result.content
    assert result["specialty_request"] == "cardiolog"


def test_unknown_words_leave_specialty_to_the_model() -> None:
    # The router must not lock a guess for wording only the model can read.
    assert specialty_key("Mujhe dil ka doctor chahiye") is None
    assert specialty_key("I need a heat specialist") is None


@pytest.mark.parametrize(
    ("text", "index"),
    [("4", 4), ("option 2", 2), ("Option 1.", 1), ("second", 2), ("#3", 3), ("4 pm", None)],
)
def test_slot_selection_index(text: str, index: int | None) -> None:
    assert slot_selection_index(text) == index


def test_cancel_and_confirmation_phrases() -> None:
    assert is_cancel_request("cancel booking")
    assert is_cancel_request("Cancel request")
    assert is_cancel_request("never mind")
    assert not is_cancel_request("cancel my appointment on monday")
    assert is_confirmation_only("yes")
    assert not is_confirmation_only("yes, but next week")
    assert normalize_phone("0300-123 4567") == "03001234567"
    assert normalize_phone("call me") is None


# --- safety gating -------------------------------------------------------


@pytest.mark.parametrize(
    "text", ["book skin specialist", "I want a dermatologist", "4", "cancel booking"]
)
def test_ordinary_requests_never_reach_the_classifier(text: str) -> None:
    classifier = CountingClassifier()
    assert classify_emergency([HumanMessage(content=text)], classifier=classifier) == (
        None,
        False,
    )
    assert classifier.calls == 0


def test_classifier_context_excludes_tool_messages() -> None:
    seen: list[list[object]] = []

    class RecordingClassifier:
        def invoke(self, messages):
            seen.append(messages)
            return SimpleNamespace(is_emergency=False, category=None)

    history = [
        HumanMessage(content="find a cardiologist"),
        tool_call("find_slots", {"specialty": "Cardiology"}, "c1"),
        ToolMessage(content="{}", tool_call_id="c1"),
        AIMessage(content="Here are times."),
        HumanMessage(content="I have a headache"),
    ]
    # SimpleNamespace is not a valid EmergencyDecision, so this reports a
    # classifier failure; the test only inspects what was sent.
    classify_emergency(history, classifier=RecordingClassifier())
    sent = seen[0][1:]  # drop the system prompt
    assert all(not isinstance(message, ToolMessage) for message in sent)
    assert all(not getattr(message, "tool_calls", None) for message in sent)


# --- graph behaviour -----------------------------------------------------


def test_dermatology_request_never_returns_cardiology_slots(monkeypatch) -> None:
    def no_repository(_session):
        raise AssertionError("slots must not be fetched for an unavailable specialty")

    monkeypatch.setattr(agent_tools, "_active_specialties", lambda: ["Cardiology"])
    monkeypatch.setattr(agent_tools, "AppointmentRepository", no_repository)
    model = FakeModel(
        tool_call("find_slots", {"specialty": "dermatologist"}, "c1"),
        tool_call("find_slots", {"specialty": "Cardiology"}, "c2"),
        tool_call("find_slots", {}, "c3"),
        AIMessage(content="Sorry, no dermatologists are available right now."),
    )
    graph = build_patient_support_graph(
        agent_model=model, emergency_classifier=CountingClassifier()
    )

    result = graph.invoke(state("book skin specialist"))

    tool_results = [m for m in result["messages"] if isinstance(m, ToolMessage)]
    assert '"specialty_unavailable": "dermatologist"' in tool_results[0].content
    assert "specialty_mismatch" in tool_results[1].content
    assert '"specialty_unavailable": "dermatolog"' in tool_results[2].content
    assert result["available_slots"] == []
    assert result["specialty_request"] == "dermatolog"
    assert "Safety check" not in result["response"]


def test_typed_number_maps_to_current_list_and_asks_for_details_first() -> None:
    slots = make_slots("Dermatology", 5)
    model = FakeModel()
    graph = build_patient_support_graph(
        agent_model=model, emergency_classifier=CountingClassifier()
    )

    result = graph.invoke(
        state("4", available_slots=slots, specialty_request="dermatolog")
    )

    assert model.calls == []
    assert result["selected_slot_id"] == slots[3]["id"]
    assert "Dr Dermatology 4" in result["response"]
    assert "full name" in result["response"]
    assert "__interrupt__" not in result


def test_typed_number_with_details_opens_confirmation_for_that_slot(monkeypatch) -> None:
    slots = make_slots("Dermatology", 5)
    patient_id = uuid4()
    monkeypatch.setattr(
        agent_tools,
        "SessionLocal",
        lambda: nullcontext(
            SimpleNamespace(
                get=lambda *_: SimpleNamespace(
                    id=patient_id, role=UserRole.PATIENT, patient_profile=object()
                )
            )
        ),
    )
    model = FakeModel()
    graph = build_patient_support_graph(
        agent_model=model,
        emergency_classifier=CountingClassifier(),
        checkpointer=MemorySaver(),
    )
    config = {"configurable": {"thread_id": str(uuid4())}}

    result = graph.invoke(
        {
            **state(
                "4",
                available_slots=slots,
                specialty_request="dermatolog",
                patient_details=DETAILS,
            ),
            "patient_id": patient_id,
        },
        config=config,
    )

    assert model.calls == []
    interrupt_value = result["__interrupt__"][0].value
    assert interrupt_value["pending_slot_id"] == slots[3]["id"]
    assert interrupt_value["slot"]["specialty"] == "Dermatology"


def test_stale_other_specialty_list_is_not_selectable() -> None:
    model = FakeModel()
    graph = build_patient_support_graph(
        agent_model=model, emergency_classifier=CountingClassifier()
    )

    result = graph.invoke(
        state(
            "4",
            available_slots=make_slots("Cardiology", 5),
            specialty_request="dermatolog",
            patient_details=DETAILS,
        )
    )

    assert model.calls == []
    assert "__interrupt__" not in result
    assert "Those times were for Cardiology" in result["response"]
    assert result["available_slots"] == []


def test_cancel_booking_clears_state_without_model_or_safety_text() -> None:
    model = FakeModel()
    classifier = CountingClassifier()
    graph = build_patient_support_graph(agent_model=model, emergency_classifier=classifier)

    result = graph.invoke(
        state(
            "cancel booking",
            available_slots=make_slots("Dermatology", 3),
            specialty_request="dermatolog",
            selected_slot_id="x",
            patient_details=DETAILS,
        )
    )

    assert result["response"] == CANCELLED_RESPONSE
    assert model.calls == [] and classifier.calls == 0
    assert result["available_slots"] == []
    assert result["specialty_request"] is None
    assert result["selected_slot_id"] is None
    assert result["patient_details"] is None
    assert "safety_caution" not in result or result["safety_caution"] is False


def test_list_shaped_model_content_is_not_replaced_by_fallback() -> None:
    model = FakeModel(
        AIMessage(
            content=[
                {"type": "text", "text": "Which specialty do you need?"},
                {"type": "thinking", "thinking": "internal"},
            ]
        )
    )
    graph = build_patient_support_graph(
        agent_model=model, emergency_classifier=CountingClassifier()
    )

    result = graph.invoke(state("I want to book an appointment"))

    assert result["response"] == "Which specialty do you need?"


def test_slot_buttons_are_only_sent_on_the_turn_that_found_them() -> None:
    model = FakeModel(AIMessage(content="Visiting hours are 9 to 5."))
    graph = build_patient_support_graph(
        agent_model=model, emergency_classifier=CountingClassifier()
    )

    result = graph.invoke(
        state(
            "what are visiting hours",
            available_slots=make_slots("Dermatology", 3),
            specialty_request="dermatolog",
        )
    )

    assert result["visible_slots"] == []
    # The stored list is kept so a later "option 2" still resolves.
    assert len(result["available_slots"]) == 3


def test_patient_details_tool_rejects_details_the_patient_never_typed() -> None:
    result = agent_tools.set_patient_details.func(
        full_name="Made Up",
        phone_number="03009999999",
        messages=[HumanMessage(content="book a dermatologist")],
        profile_details=None,
    )
    assert result["error"]["code"] == "patient_details_not_provided"

    accepted = agent_tools.set_patient_details.func(
        full_name="Test Patient",
        phone_number="0300 1234567",
        messages=[HumanMessage(content="Test Patient 0300-1234567")],
        profile_details=None,
    )
    assert accepted["patient_details"] == DETAILS


def test_booking_requires_patient_details() -> None:
    slots = make_slots("Dermatology", 1)
    result = agent_tools.book_appointment.func(
        slot_id=slots[0]["id"],
        patient_id=uuid4(),
        conversation_id=uuid4(),
        available_slots=slots,
        emergency_safety_fired=False,
        patient_details=None,
        specialty_request="dermatolog",
    )
    assert result["error"]["code"] == "patient_details_required"
