import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage

from doctorly.agents.booking_rules import (
    is_cancel_request,
    is_confirmation_only,
    slot_selection_index,
)
from doctorly.agents.language import (
    DEFAULT_LANGUAGE,
    SUPPORTED_LANGUAGES,
    conversation_language,
    detect_language,
)
from doctorly.core.llm import get_cached_llm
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
# Wording that is not a symptom but still signals urgency or danger. Only a
# message matching this or a symptom pattern is sent to the LLM classifier.
_URGENCY_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\b(?:urgent(?:ly)?|emergency|immediately|right\s+now|asap|severe\w*|"
        r"hurt\w*|harm\w*|injur\w*|accident|collaps\w*|faint\w*|"
        r"seizure|fit|allerg\w*|swell\w*|unconscious|chest|blood\w*|"
        r"suicid\w*|overdos\w*|poison\w*|die|died|dying|dead|death|kill\w*|"
        r"danger\w*|unsafe|weapon|attack\w*|abuse\w*|assault\w*|"
        r"hopeless\w*|worthless|desperate|panic\w*)\b",
        # Veiled risk phrasing must still reach the classifier.
        r"\b(?:not\s+safe|give\s+up|end\s+it|can'?t\s+go\s+on|"
        r"(?:do|done)\s+something|want\s+to\s+disappear|no\s+reason\s+to\s+live|"
        r"feel(?:ing)?\s+like\s+i\s+(?:might|will|could|want))\b",
        r"\b(?:fori|jaldi|khatra|behosh|marna|mar\s+jaun|jaan)\b",
        r"(?:فوری|ہنگامی|خطرہ|مرنا|جان)",
    )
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


def needs_safety_review(text: str) -> bool:
    """Cheap pre-check: only these messages are worth a classifier call."""
    if (
        slot_selection_index(text) is not None
        or is_confirmation_only(text)
        or is_cancel_request(text)
    ):
        return False
    if detect_language(text) == "other":
        # The keyword pre-check only knows English and Urdu, so messages in
        # other languages always go to the multilingual classifier.
        return True
    return mentions_symptom_or_pain(text) or any(
        pattern.search(text) for pattern in _URGENCY_PATTERNS
    )


def emergency_response(category: str | None, language: str = DEFAULT_LANGUAGE) -> str:
    """Fixed emergency guidance in one supported language (English fallback)."""
    if language not in SUPPORTED_LANGUAGES:
        language = DEFAULT_LANGUAGE
    details = _CATEGORIES.get(category or "general", _CATEGORIES["general"])
    parts = [details["guidance"][language]]
    if category != "self_harm":
        parts.append(_CATALOG["booking_wait"][language])
    return "\n".join(parts)


def classifier_caution(language: str = DEFAULT_LANGUAGE) -> str:
    if language not in SUPPORTED_LANGUAGES:
        language = DEFAULT_LANGUAGE
    return _CATALOG["classifier_caution"][language]


# Every phone number and service name in the fixed text must survive a
# translation unchanged, or the English text is used instead.
_CONTACT_TOKENS = re.compile(r"\d[\d-]*\d|\d")


def _translate(
    english_text: str, patient_text: str, translator: object | None
) -> str | None:
    try:
        model = translator or get_cached_llm()
        reply = model.invoke(  # type: ignore[attr-defined]
            [
                SystemMessage(
                    content=(
                        "Translate the safety message into the language the "
                        "patient wrote in. Translate faithfully: do not add, "
                        "remove or soften anything, and give no medical advice. "
                        "Keep every phone number and the names Rescue and Edhi "
                        "exactly as written. Reply with the translation only."
                    )
                ),
                HumanMessage(
                    content=(
                        f"Patient message:\n{patient_text}\n\n"
                        f"Safety message:\n{english_text}"
                    )
                ),
            ]
        )
    except Exception:
        return None
    translated = _text_of(reply).strip() if isinstance(reply, BaseMessage) else ""
    if isinstance(reply, str):
        translated = reply.strip()
    if not translated:
        return None
    if set(_CONTACT_TOKENS.findall(english_text)) - set(
        _CONTACT_TOKENS.findall(translated)
    ):
        return None
    return translated


def _localize(
    english_text: str,
    fixed_text: str,
    language: str,
    patient_text: str | None,
    translator: object | None,
) -> str:
    if language in SUPPORTED_LANGUAGES or not patient_text:
        return fixed_text
    translated = _translate(english_text, patient_text, translator)
    if translated is None or translated == english_text:
        return english_text
    # The checked English text stays underneath, so the guidance is still
    # there if the translation reads badly.
    return f"{translated}\n\n{english_text}"


def localized_emergency_response(
    category: str | None,
    messages: list[BaseMessage],
    translator: object | None = None,
) -> str:
    """Emergency guidance in the language of the conversation."""
    language, sample = conversation_language(messages)
    return _localize(
        emergency_response(category, DEFAULT_LANGUAGE),
        emergency_response(category, language),
        language,
        sample,
        translator,
    )


def localized_classifier_caution(
    messages: list[BaseMessage], translator: object | None = None
) -> str:
    language, sample = conversation_language(messages)
    return _localize(
        classifier_caution(DEFAULT_LANGUAGE),
        classifier_caution(language),
        language,
        sample,
        translator,
    )


def _classifier_prompt() -> str:
    return (
        "Classify whether the recent patient conversation indicates an immediate "
        "medical or personal safety emergency. Return is_emergency and one category "
        "when true, otherwise category null. Categories: general, heart_attack, "
        "overdose, poisoning, self_harm, breathing, unconsciousness, bleeding, "
        "stroke, seizure, allergy, severe_pain, pregnancy. Messages may be in any "
        "language, including Urdu and Roman Urdu. Consider context across "
        "the recent messages. Do not diagnose, give advice, or write a response."
    )


@lru_cache(maxsize=1)
def _default_classifier() -> object:
    return get_cached_llm().with_structured_output(EmergencyDecision)


def _text_of(message: BaseMessage) -> str:
    content = message.content
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            part if isinstance(part, str) else str(part.get("text", ""))
            for part in content
            if isinstance(part, (str, dict))
        ).strip()
    return ""


def _classifier_context(messages: list[BaseMessage]) -> list[BaseMessage]:
    """Plain patient/assistant text only.

    Tool calls and tool results are dropped: sending orphan tool messages to a
    structured-output model can make the provider reject the request, which
    used to surface as a false "safety check unavailable" caution.
    """
    context: list[BaseMessage] = []
    for message in messages:
        if isinstance(message, HumanMessage):
            text = _text_of(message)
            if text:
                context.append(HumanMessage(content=text))
        elif isinstance(message, AIMessage):
            text = _text_of(message)
            if text:
                context.append(AIMessage(content=text))
    while context and not isinstance(context[0], HumanMessage):
        context.pop(0)
    return context


def classify_emergency(
    messages: list[BaseMessage], classifier: object | None = None
) -> tuple[str | None, bool]:
    """Return (emergency category or None, classifier_failed).

    Rules run first and catch clear emergencies without a model. The LLM
    classifier runs only when the latest message mentions a symptom or an
    urgency signal, so ordinary booking turns cost no extra model call and
    can never receive the classifier-failure caution.
    """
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

    if not needs_safety_review(latest.content):
        return None, False

    recent_messages = _classifier_context(list(messages)[-8:])
    try:
        model = classifier or _default_classifier()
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
