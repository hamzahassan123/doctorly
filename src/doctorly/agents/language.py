"""Lightweight, deterministic language detection for patient messages.

Fixed safety text exists for English ("en"), Urdu script ("ur") and Roman
Urdu ("roman_ur"). Anything else that is clearly written in another language
is reported as "other" so the caller can translate the fixed English text.
Short or ambiguous messages (a number, a name) return None, and the
conversation's earlier language is used instead, which keeps replies in one
language across the conversation.
"""

import re
from collections.abc import Iterable

from langchain_core.messages import BaseMessage, HumanMessage

SUPPORTED_LANGUAGES = ("en", "ur", "roman_ur")
DEFAULT_LANGUAGE = "en"

# Letters used by Urdu but not by Arabic (ٹ ڈ ڑ ں ھ ہ ی ے گ پ چ ژ ک).
_URDU_LETTERS = re.compile(r"[\u0679\u0688\u0691\u06BA\u06BE\u06C1\u06CC\u06D2\u06AF\u067E\u0686\u0698\u06A9]")
_ARABIC_SCRIPT = re.compile(r"[\u0600-\u06FF\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF]")
# Letters from scripts other than Latin and Arabic (Devanagari, Bengali,
# Gurmukhi, Chinese, Japanese, Korean, Cyrillic, Greek, Thai, ...).
_OTHER_SCRIPT = re.compile(
    r"[\u0370-\u03FF\u0400-\u04FF\u0900-\u0DFF\u0E00-\u0E7F"
    r"\u3040-\u30FF\u3400-\u9FFF\uAC00-\uD7AF]"
)
_ACCENTED_LATIN = re.compile(r"[\u00C0-\u024F]")
_WORD = re.compile(r"[^\W\d_]+(?:'[^\W\d_]+)?")

_ROMAN_URDU_WORDS = frozenset(
    """
    hai hain hay hun hoon ho raha rahi rahe tha thi thay mujhe mujhko mera meri
    mere hum humein ham aap ap apna apni apne tum kya kyun kaise kahan nahi nahin
    nai mein main ka ki ke ko se par pe aur ya bhi bohat bahut bohot zyada ziyada
    kar karo karein kardo kr krna karna lagta lag gaya gayi gai liya li diya di
    abhi jaldi fori madad bachao bacha bachay bachi dard takleef bukhar saans
    sans khoon khun chakkar ulti kamzori dil dawa dawai zeher zahar behosh
    marna jaan sakta sakti chahiye chahta chahti wala wali walay kuch koi
    """.split()
)
_ENGLISH_WORDS = frozenset(
    """
    the a an i i'm im my me is am are was were have has had do does did can
    cannot can't will would should and or but not no to of in on at for with
    from this that it it's he she they we you your our their help please pain
    hurts hurt feel feeling think having took taken someone child chest heart
    breathe breathing bleeding emergency need want doctor appointment now
    after before very so too really bad got been be just again since there
    here what how why when all him her his them us its if then still
    book booking specialist slot cancel reschedule visit clinic hospital
    hours time today tomorrow morning evening yes ok okay thanks thank
    """.split()
)
# Frequent words of other Latin-script languages (Spanish, French,
# Portuguese, Italian, German, Turkish, Indonesian/Malay). Matching any of
# them, more than English or Roman Urdu words, marks the text as "other".
_OTHER_LATIN_WORDS = frozenset(
    """
    el la los las del que una es por con para tengo duele dolor ayuda mucho
    pecho estoy muy je j'ai suis est les des une pas avec pour mal aide
    poitrine moi eu tenho estou dor ajuda não nao com uma muito ich bin
    habe nicht und der die das ein eine mein meine hilfe schmerzen sono
    non che aiuto dolore molto ben bir ve var yok yardım ağrı çok saya
    tidak dan ini sakit tolong dada
    """.split()
)


def detect_language(text: str) -> str | None:
    """Return "en", "ur", "roman_ur", "other", or None when unclear."""
    if not text or not text.strip():
        return None
    if _URDU_LETTERS.search(text):
        return "ur"
    if _ARABIC_SCRIPT.search(text) or _OTHER_SCRIPT.search(text):
        # Arabic, Persian and non-Latin scripts get a translated reply.
        return "other"

    words = _WORD.findall(text.casefold())
    if not words:
        return None
    roman_urdu = sum(word in _ROMAN_URDU_WORDS for word in words)
    english = sum(word in _ENGLISH_WORDS for word in words)
    foreign = sum(word in _OTHER_LATIN_WORDS for word in words)
    if foreign > max(roman_urdu, english) or (
        _ACCENTED_LATIN.search(text) and not roman_urdu and english * 4 < len(words)
    ):
        return "other"
    if roman_urdu > english:
        return "roman_ur"
    if english > roman_urdu:
        return "en"
    if roman_urdu:
        # Mixed wording such as "help, dard": Roman Urdu speakers often
        # borrow English words, while English speakers rarely do the reverse.
        return "roman_ur"
    return None


def _human_texts(messages: Iterable[BaseMessage]) -> list[str]:
    texts: list[str] = []
    for message in messages:
        if isinstance(message, HumanMessage) and isinstance(message.content, str):
            texts.append(message.content)
    return texts


def conversation_language(messages: Iterable[BaseMessage]) -> tuple[str, str | None]:
    """Return (language, sample text) for the reply.

    The latest patient message decides; when it is unclear, earlier patient
    messages are used so the conversation stays in one language. The sample
    is the patient text written in that language, which a translator needs
    when the language is "other".
    """
    for text in reversed(_human_texts(messages)):
        language = detect_language(text)
        if language is not None:
            return language, text
    return DEFAULT_LANGUAGE, None
