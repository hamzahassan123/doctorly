"""Deterministic booking rules shared by the graph, tools and chat route.

These helpers never call a model. They map patient wording to a stable
specialty key, recognise short control replies (slot numbers, cancel,
typed confirmations) and validate contact details.
"""

import difflib
import re

# Clinical word stems, checked first. Order matters: more specific stems
# must come before shorter prefixes (``orthodont`` before ``ortho``).
_STEMS: tuple[tuple[str, str], ...] = (
    ("dermatolog", "dermatolog"),
    ("derma", "dermatolog"),
    ("cardiolog", "cardiolog"),
    ("cardiac", "cardiolog"),
    ("cardio", "cardiolog"),
    ("paediatric", "pediatric"),
    ("pediatric", "pediatric"),
    ("orthodont", "dent"),
    ("orthopaedic", "orthop"),
    ("orthoped", "orthop"),
    ("ortho", "orthop"),
    ("ophthalm", "ophthalm"),
    ("otolaryngolog", "ent"),
    ("neurolog", "neurolog"),
    ("neuro", "neurolog"),
    ("gastroenterolog", "gastroenterolog"),
    ("gastro", "gastroenterolog"),
    ("gynaecolog", "gynecolog"),
    ("gynecolog", "gynecolog"),
    ("gynae", "gynecolog"),
    ("gyne", "gynecolog"),
    ("obstetric", "gynecolog"),
    ("dentist", "dent"),
    ("dental", "dent"),
    ("psychiatr", "psychiatr"),
    ("psycholog", "psycholog"),
    ("urolog", "urolog"),
    ("nephrolog", "nephrolog"),
    ("pulmonolog", "pulmonolog"),
    ("oncolog", "oncolog"),
    ("endocrinolog", "endocrinolog"),
    ("endocrin", "endocrinolog"),
    ("rheumatolog", "rheumatolog"),
    ("hematolog", "hematolog"),
    ("haematolog", "hematolog"),
    ("radiolog", "radiolog"),
)

# Lay words, matched as whole words only and only when no clinical stem is
# present, so "my child needs a cardiologist" resolves to cardiology.
_LAY_TERMS: dict[str, str] = {
    **dict.fromkeys(("skin", "rash", "acne", "eczema", "jild"), "dermatolog"),
    **dict.fromkeys(("heart",), "cardiolog"),
    **dict.fromkeys(
        ("child", "children", "kid", "kids", "baby", "babies", "infant", "bacha", "bachay", "bachon"),
        "pediatric",
    ),
    **dict.fromkeys(("bone", "bones", "joint", "joints", "fracture"), "orthop"),
    **dict.fromkeys(("eye", "eyes", "vision", "aankh", "aankhon"), "ophthalm"),
    **dict.fromkeys(("ear", "ears", "nose", "throat", "ent"), "ent"),
    **dict.fromkeys(("brain", "nerve", "nerves", "migraine"), "neurolog"),
    **dict.fromkeys(("stomach", "liver", "pait"), "gastroenterolog"),
    **dict.fromkeys(("teeth", "tooth", "dent"), "dent"),
    **dict.fromkeys(("kidney", "kidneys"), "nephrolog"),
    **dict.fromkeys(("lung", "lungs", "asthma"), "pulmonolog"),
    **dict.fromkeys(("cancer", "tumor", "tumour"), "oncolog"),
    **dict.fromkeys(("diabetes", "thyroid", "hormone", "hormones"), "endocrinolog"),
    **dict.fromkeys(("women", "woman", "pregnancy", "pregnant"), "gynecolog"),
    **dict.fromkeys(("mental", "depression", "anxiety"), "psychiatr"),
    **dict.fromkeys(("urine", "urinary", "bladder", "prostate"), "urolog"),
}
_PHRASES: tuple[tuple[str, str], ...] = (
    ("general physician", "general"),
    ("general practitioner", "general"),
    ("general medicine", "general"),
    ("family medicine", "general"),
    ("family doctor", "general"),
    ("internal medicine", "general"),
)
_KEYS = frozenset(
    {key for _stem, key in _STEMS} | set(_LAY_TERMS.values()) | {"general"}
)
_GENERIC_OLOGY = re.compile(r"^([a-z]+olog)(?:y|ist|ists|ical|ic)?$")


def specialty_key(text: str | None, *, lay_terms: bool = True) -> str | None:
    """Map free text or a specialty name to a stable key, or None.

    With ``lay_terms=False`` only clinical wording ("dermatologist",
    "cardiology") counts, so a passing word like "child" cannot switch a
    specialty the patient already chose.
    """
    if not text:
        return None
    lowered = text.casefold().strip()
    if lowered in _KEYS:
        return lowered
    for phrase, key in _PHRASES:
        if phrase in lowered:
            return key
    tokens = re.findall(r"[a-z]+", lowered)
    if "gp" in tokens:
        return "general"
    for token in tokens:
        for stem, key in _STEMS:
            if token.startswith(stem):
                return key
        generic = _GENERIC_OLOGY.match(token)
        if generic:
            return generic.group(1)
    if not lay_terms:
        return None
    for token in tokens:
        if token in _LAY_TERMS:
            return _LAY_TERMS[token]
    return None


def match_specialties(requested: str, catalog: list[str]) -> list[str]:
    """Return catalog specialty names that match the requested specialty."""
    key = specialty_key(requested)
    if key:
        return [
            name
            for name in catalog
            if (specialty_key(name) or name.casefold().strip()) == key
        ]
    wanted = requested.casefold().strip()
    if not wanted:
        return []
    return [
        name
        for name in catalog
        if wanted in name.casefold() or name.casefold() in wanted
    ]


# Filler words that never name a specialty; skipped when guessing typos.
_FILLER = frozenset(
    {
        "specialist", "specialists", "doctor", "doctors", "dr", "need", "want",
        "book", "booking", "appointment", "with", "for", "please", "the",
        "find", "see", "show", "some", "any", "have", "you", "do", "can",
    }
)
_FUZZY_CUTOFF = 0.8
_FUZZY_MIN_LENGTH = 4


def suggest_specialties(requested: str, catalog: list[str]) -> list[str]:
    """Guess which catalog specialties a misspelled request meant.

    Only used when ``requested`` matched nothing, e.g. "heat specialist" ->
    ["Cardiology"] or "dermatologyst" -> ["Dermatology"]. The result is a
    suggestion for the agent to confirm with the patient, never applied on
    its own: "heat" is also a real word.
    """
    if not requested:
        return []
    known_key = specialty_key(requested)
    catalog_key_set = {specialty_key(name) or name.casefold().strip() for name in catalog}
    # A recognised specialty is not a typo. The generic "-ology" rule can
    # produce made-up keys ("dermotolog"), which are still worth checking.
    if known_key and (known_key in _KEYS or known_key in catalog_key_set):
        return []
    # Known words (lay terms, clinical stems, catalog names) -> specialty key.
    vocabulary: dict[str, str] = {
        word: key for word, key in _LAY_TERMS.items() if len(word) >= _FUZZY_MIN_LENGTH
    }
    vocabulary.update({stem: key for stem, key in _STEMS})
    catalog_keys: dict[str, list[str]] = {}
    for name in catalog:
        key = specialty_key(name) or name.casefold().strip()
        catalog_keys.setdefault(key, []).append(name)
        for word in re.findall(r"[a-z]+", name.casefold()):
            if len(word) >= _FUZZY_MIN_LENGTH:
                vocabulary.setdefault(word, key)

    suggestions: list[str] = []
    for token in re.findall(r"[a-z]+", requested.casefold()):
        if len(token) < _FUZZY_MIN_LENGTH or token in _FILLER:
            continue
        candidates = set(difflib.get_close_matches(token, vocabulary, n=3, cutoff=_FUZZY_CUTOFF))
        # Clinical stems are word prefixes: also compare a same-length prefix,
        # so "cardiolgist" or "dermotologist" still find their stem.
        for stem, _key in _STEMS:
            if len(stem) >= 5 and difflib.SequenceMatcher(
                None, token[: len(stem)], stem
            ).ratio() >= _FUZZY_CUTOFF + 0.05:
                candidates.add(stem)
        for word in sorted(candidates):
            for name in catalog_keys.get(vocabulary[word], []):
                if name not in suggestions:
                    suggestions.append(name)
    return suggestions


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().casefold()).strip(" .!?")


_CANCEL = re.compile(
    r"(?:please\s+)?(?:no,?\s+)?"
    r"(?:cancel|stop|never\s*mind|nevermind|forget\s+it|start\s+over|reset|abort)"
    r"(?:\s+(?:it|that|this|the|my|booking|request|booking\s+request|please|now))*"
    r"(?:\s+please)?"
    r"|(?:no,?\s+)?(?:don'?t|do\s+not)\s+book(?:\s+it|\s+that)?"
    r"|rehne\s+do|cancel\s+kar\s*do|cancel\s+kardo"
)


def is_cancel_request(text: str) -> bool:
    """True for a short request to drop the booking in progress."""
    return bool(_CANCEL.fullmatch(_normalize(text)))


_ORDINALS = {
    "first": 1, "1st": 1, "one": 1,
    "second": 2, "2nd": 2, "two": 2,
    "third": 3, "3rd": 3, "three": 3,
    "fourth": 4, "4th": 4, "four": 4,
    "fifth": 5, "5th": 5, "five": 5,
}
_SLOT_SELECTION = re.compile(
    r"(?:(?:i'?ll\s+take|i\s+(?:choose|want|pick)|choose|pick|select|book)\s+)?"
    r"(?:the\s+)?(?:(?:option|slot|number|no\.?)\s*|#)?"
    r"(\d{1,2}|first|second|third|fourth|fifth|1st|2nd|3rd|4th|5th|one|two|three|four|five)"
    r"(?:\s+(?:one|option|slot))?(?:,?\s+please)?"
)


def slot_selection_index(text: str) -> int | None:
    """Return the 1-based option number for a bare slot selection, else None."""
    match = _SLOT_SELECTION.fullmatch(_normalize(text))
    if not match:
        return None
    value = match.group(1)
    return int(value) if value.isdigit() else _ORDINALS[value]


_CONFIRMATION = re.compile(
    r"(?:yes(?:,?\s+please)?|yes,?\s+confirm(?:\s+(?:it|booking|the\s+booking))?|"
    r"confirm(?:\s+(?:it|booking|the\s+booking))?|book\s+it|i\s+confirm|"
    r"yes,?\s+i\s+confirm|ok(?:ay)?|sure|haan|ji|jee|theek\s+hai|go\s+ahead)"
)


def is_confirmation_only(text: str) -> bool:
    """True for a bare typed agreement such as "yes" or "confirm"."""
    return bool(_CONFIRMATION.fullmatch(_normalize(text)))


def normalize_phone(value: str) -> str | None:
    """Return a compact phone number, or None when it is not plausible."""
    compact = re.sub(r"[\s\-().]", "", value.strip())
    return compact if re.fullmatch(r"\+?\d{7,15}", compact) else None


def digits(value: str) -> str:
    return re.sub(r"\D", "", value)
