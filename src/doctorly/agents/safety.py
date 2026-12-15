import json
import re
from pathlib import Path
from typing import Any

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage

from doctorly.core.llm import get_llm
from doctorly.schemas.agent import EmergencyDecision
from doctorly.services.llm_reliability import invoke_with_retry

_CATALOG = json.loads(
    Path(__file__).with_name("emergency_messages.json").read_text(encoding="utf-8")
)
_CATEGORIES: dict[str, dict[str, Any]] = _CATALOG["categories"]
_EMERGENCY_PATTERNS = {
    category: tuple(
        re.compile(pattern, re.IGNORECASE) for pattern in details["patterns"]
    )
    for category, details in _CATEGORIES.items()
}
_SYMPTOM_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\b(?:pain|ache|headache|fever|bleeding|breath(?:ing)?|dizz(?:y|iness)|"
        r"nausea|vomit(?:ing)?|weakness|numb(?:ness)?|symptom|injur(?:y|ed))\b",
        r"\b(?:dard|takleef|bukhar|chakkar|ulti|kamzori|saans|kh(?:oon|un))\b",
        r"(?:درد|تکلیف|بخار|چکر|قے|الٹی|کمزوری|سانس|خون)",
    )
)
_SLOT_ONLY = re.compile(
    r"(?:option\s*)?(?:\d{1,2}|first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th)",
    re.IGNORECASE,
)
_CONFIRMATION_ONLY = re.compile(
    r"(?:yes(?:,?\s+please)?|confirm(?:\s+booking)?|"
    r"yes,?\s+confirm(?:\s+booking)?|book it|i confirm|yes,?\s+i confirm)",
    re.IGNORECASE,
)


def detect_emergency_category(text: str) -> str | None:
    for category, patterns in _EMERGENCY_PATTERNS.items():
        if category != "general" and any(pattern.search(text) for pattern in patterns):
            return category
    return None


def is_emergency(text: str) -> bool:
    return detect_emergency_category(text) is not None


def mentions_symptom_or_pain(text: str) -> bool:
    return any(pattern.search(text) for pattern in _SYMPTOM_PATTERNS)


def emergency_response(category: str | None) -> str:
    details = _CATEGORIES.get(category or "general", _CATEGORIES["general"])
    labels = _CATALOG["labels"]
    sections = [
        "\n".join(
            part
            for part in (
                labels[language],
                details["guidance"][language],
                None if category == "self_harm" else _CATALOG["booking_wait"][language],
            )
            if part is not None
        )
        for language in ("en", "ur", "roman_ur")
    ]
    return "\n\n".join(sections)


def classifier_caution() -> str:
    labels = _CATALOG["labels"]
    return "\n\n".join(
        f"{labels[language]}\n{_CATALOG['classifier_caution'][language]}"
        for language in ("en", "ur", "roman_ur")
    )


def _classifier_prompt() -> str:
    return (
        "Classify whether the recent patient conversation indicates an immediate "
        "medical or personal safety emergency. Return is_emergency and one category "
        "when true, otherwise category null. Categories: general, heart_attack, "
        "overdose, poisoning, self_harm, breathing, unconsciousness, bleeding, "
        "stroke, seizure, allergy, severe_pain, pregnancy. Consider context across "
        "the recent messages. Do not diagnose, give advice, or write a response."
    )


def classify_emergency(
    messages: list[BaseMessage], classifier: object | None = None
) -> tuple[str | None, bool]:
    latest = next(
        (
            message
            for message in reversed(messages)
            if isinstance(message, HumanMessage)
        ),
        None,
    )
    if latest is None or not isinstance(latest.content, str):
        raise ValueError("Emergency check requires a text patient message")

    rule_category = detect_emergency_category(latest.content)
    if rule_category is not None:
        return rule_category, False

    normalized = latest.content.strip().lower().rstrip(".!?")
    if _SLOT_ONLY.fullmatch(normalized) or _CONFIRMATION_ONLY.fullmatch(normalized):
        return None, False

    recent_messages = messages[-8:]
    try:
        model = classifier or get_llm().with_structured_output(EmergencyDecision)
        decision = invoke_with_retry(
            lambda: model.invoke(  # type: ignore[attr-defined]
                [SystemMessage(content=_classifier_prompt()), *recent_messages]
            )
        )
        decision = EmergencyDecision.model_validate(decision)
        if decision.is_emergency:
            return decision.category or "general", False
        return None, False
    except Exception:
        return None, True
