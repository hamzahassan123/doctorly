from typing import Literal

from doctorly.schemas.common import ApiSchema


class EmergencyDecision(ApiSchema):
    is_emergency: bool
    category: (
        Literal[
            "general",
            "heart_attack",
            "overdose",
            "poisoning",
            "self_harm",
            "breathing",
            "unconsciousness",
            "bleeding",
            "stroke",
            "seizure",
            "allergy",
            "severe_pain",
            "pregnancy",
        ]
        | None
    )
