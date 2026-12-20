from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from doctorly.agents.graph import build_patient_support_graph
from doctorly.agents.language import conversation_language, detect_language
from doctorly.agents.safety import (
    _CATALOG,
    _CATEGORIES,
    emergency_response,
    localized_classifier_caution,
    localized_emergency_response,
    needs_safety_review,
)
from doctorly.schemas.agent import EmergencyDecision

EN_GENERAL = _CATEGORIES["general"]["guidance"]["en"]
UR_GENERAL = _CATEGORIES["general"]["guidance"]["ur"]
ROMAN_GENERAL = _CATEGORIES["general"]["guidance"]["roman_ur"]


class NoEmergencyClassifier:
    def invoke(self, _messages):
        return EmergencyDecision(is_emergency=False, category=None)


class EmergencyClassifier:
    def invoke(self, _messages):
        return EmergencyDecision(is_emergency=True, category="general")


class NoModel:
    def bind_tools(self, _tools):
        raise AssertionError("Emergency requests must bypass the agent")


class FakeTranslator:
    def __init__(self, reply: str | Exception) -> None:
        self.reply = reply
        self.calls = 0

    def invoke(self, _messages):
        self.calls += 1
        if isinstance(self.reply, Exception):
            raise self.reply
        return AIMessage(content=self.reply)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("I think I'm having a heart attack", "en"),
        ("My child swallowed poison", "en"),
        ("مجھے دل کا دورہ پڑ رہا ہے", "ur"),
        ("Mujhe dil ka daura ho raha hai", "roman_ur"),
        ("Bachay ne zeher pee liya hai", "roman_ur"),
        ("Me duele mucho el pecho", "other"),
        ("J'ai mal à la poitrine", "other"),
        ("मुझे सीने में दर्द है", "other"),
        ("أشعر بألم في صدري", "other"),
        ("1", None),
        ("Ali Khan", None),
    ],
)
def test_detect_language(text: str, expected: str | None) -> None:
    assert detect_language(text) == expected


def test_ambiguous_message_keeps_the_conversation_language() -> None:
    messages = [
        HumanMessage(content="Mujhe appointment chahiye"),
        AIMessage(content="Kis doctor ke saath?"),
        HumanMessage(content="overdose"),
    ]
    assert conversation_language(messages)[0] == "roman_ur"
    assert conversation_language([HumanMessage(content="1")])[0] == "en"


@pytest.mark.parametrize("language", ["en", "ur", "roman_ur"])
def test_emergency_response_uses_one_language(language: str) -> None:
    response = emergency_response("general", language)
    others = {"en", "ur", "roman_ur"} - {language}

    assert _CATEGORIES["general"]["guidance"][language] in response
    assert _CATALOG["booking_wait"][language] in response
    for other in others:
        assert _CATEGORIES["general"]["guidance"][other] not in response
    assert "051-111-555-911" in response


@pytest.mark.parametrize(
    ("text", "expected", "absent"),
    [
        ("I think I'm having a heart attack", EN_GENERAL, UR_GENERAL),
        ("مجھے دل کا دورہ پڑ رہا ہے", UR_GENERAL, EN_GENERAL),
        ("Mujhe dil ka dora pad raha hai", ROMAN_GENERAL, EN_GENERAL),
    ],
)
def test_graph_emergency_reply_matches_patient_language(
    text: str, expected: str, absent: str
) -> None:
    graph = build_patient_support_graph(
        agent_model=NoModel(), emergency_classifier=NoEmergencyClassifier()
    )
    result = graph.invoke(
        {
            "messages": [HumanMessage(content=text)],
            "patient_id": uuid4(),
            "conversation_id": uuid4(),
        }
    )

    assert result["intent"] == "emergency"
    assert expected in result["response"]
    assert absent not in result["response"]


def test_other_language_is_screened_and_translated() -> None:
    text = "Me duele mucho el pecho y no puedo respirar"
    assert needs_safety_review(text)

    translation = (
        "Su mensaje puede describir una emergencia. Llame al hospital al "
        "051-111-555-911, Rescue 1122 o Edhi 115 ahora."
    )
    translator = FakeTranslator(translation)
    graph = build_patient_support_graph(
        agent_model=NoModel(),
        emergency_classifier=EmergencyClassifier(),
        emergency_translator=translator,
    )
    result = graph.invoke(
        {
            "messages": [HumanMessage(content=text)],
            "patient_id": uuid4(),
            "conversation_id": uuid4(),
        }
    )

    assert result["intent"] == "emergency"
    assert translator.calls == 1
    assert result["response"].startswith(translation)
    # The checked English guidance stays underneath the translation.
    assert EN_GENERAL in result["response"]
    assert UR_GENERAL not in result["response"]


@pytest.mark.parametrize(
    "translator",
    [
        FakeTranslator(RuntimeError("provider down")),
        # A translation that drops the phone numbers is not trusted.
        FakeTranslator("Su mensaje puede describir una emergencia."),
    ],
)
def test_failed_translation_falls_back_to_english(translator: FakeTranslator) -> None:
    messages = [HumanMessage(content="Me duele mucho el pecho")]

    response = localized_emergency_response("general", messages, translator)

    assert response == emergency_response("general", "en")


def test_classifier_caution_follows_conversation_language() -> None:
    caution = localized_classifier_caution(
        [HumanMessage(content="Mujhe sar mein dard hai")]
    )
    assert caution == _CATALOG["classifier_caution"]["roman_ur"]
