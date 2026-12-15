from datetime import date
from typing import Literal

from pydantic import Field

from doctorly.schemas.common import ApiSchema


class RouteDecision(ApiSchema):
    intent: Literal["faq", "booking", "emergency", "clarifying"]
    confidence: float = Field(ge=0, le=1)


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


class BookingPreferences(ApiSchema):
    specialty: str | None = Field(default=None, max_length=120)
    doctor_name: str | None = Field(default=None, max_length=200)
    start_date: date | None = None
    end_date: date | None = None
    time_of_day: Literal["morning", "afternoon", "evening"] | None = None
    needs_staff_review: bool = False
