from datetime import datetime
from uuid import UUID

from doctorly.models.enums import AppointmentStatus
from doctorly.schemas.catalog import AvailabilitySlotRead, DoctorRead
from doctorly.schemas.common import ApiSchema


class AppointmentCreate(ApiSchema):
    availability_slot_id: UUID


class AppointmentReschedule(ApiSchema):
    availability_slot_id: UUID


class AppointmentSlotRead(AvailabilitySlotRead):
    doctor: DoctorRead | None = None


class AppointmentRead(ApiSchema):
    id: UUID
    patient_id: UUID
    availability_slot_id: UUID
    status: AppointmentStatus
    is_flagged: bool
    flag_reason: str | None
    created_at: datetime
    updated_at: datetime
    availability_slot: AppointmentSlotRead
