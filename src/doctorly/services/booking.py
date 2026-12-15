import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from doctorly.models import Appointment, User, UserRole
from doctorly.repositories.appointments import AppointmentRepository
from doctorly.services.email import send_booking_confirmation_email
from doctorly.services.errors import SlotUnavailableError
from langsmith import traceable

logger = logging.getLogger(__name__)

_MULTIPLE_BOOKINGS_REASON = "multiple_bookings_24h"
_EMERGENCY_SAFETY_REASON = "emergency_safety_check"


def _trigger_booking_email(patient: User, appointment: Appointment) -> None:
    slot = appointment.availability_slot
    if slot is None or not patient.email:
        return

    async def _send() -> None:
        try:
            await send_booking_confirmation_email(
                recipient=patient.email,
                summary=f"Appointment with {slot.doctor.display_name}",
                start=slot.starts_at,
                end=slot.ends_at,
                location=slot.doctor.display_name,
                description=f"Appointment with Dr. {slot.doctor.display_name}",
                uid=str(appointment.id),
            )
        except Exception as error:
            logger.warning(
                "Appointment email delivery failed",
                extra={"error_type": type(error).__name__},
            )

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(_send())
        return

    loop.create_task(_send())


class BookingService:
    def __init__(self, session: Session) -> None:
        self.session = session
        self.appointments = AppointmentRepository(session)

    @traceable
    def book(
        self,
        patient: User,
        slot_id: UUID,
        *,
        booking_request_id: UUID | None = None,
        emergency_safety_fired: bool = False,
    ) -> Appointment:
        if patient.role != UserRole.PATIENT or patient.patient_profile is None:
            raise PermissionError(
                "A patient profile is required to book an appointment"
            )

        if booking_request_id is not None:
            existing = self.appointments.get_by_booking_request_id(booking_request_id)
            if existing is not None:
                if (
                    existing.patient_id != patient.id
                    or existing.availability_slot_id != slot_id
                ):
                    raise SlotUnavailableError()
                return existing

        slot = self.appointments.get_available_slot(slot_id)
        if slot is None or self.appointments.check_conflicts(slot_id):
            raise SlotUnavailableError()

        now = datetime.now(UTC)
        recent_bookings = self.appointments.count_bookings_since(
            patient.id,
            now - timedelta(hours=24),
            through=now,
        )
        if emergency_safety_fired:
            flag_reason = _EMERGENCY_SAFETY_REASON
        elif recent_bookings >= 2:
            flag_reason = _MULTIPLE_BOOKINGS_REASON
        else:
            flag_reason = None
        appointment = self.appointments.create_appointment(patient.id, slot_id)
        appointment.booking_request_id = booking_request_id
        appointment.availability_slot = slot
        appointment.is_flagged = flag_reason is not None
        appointment.flag_reason = flag_reason
        try:
            self.session.flush()
            self.session.commit()
        except IntegrityError as exc:
            self.session.rollback()
            if booking_request_id is not None and _is_booking_request_conflict(exc):
                existing = self.appointments.get_by_booking_request_id(
                    booking_request_id
                )
                if (
                    existing is not None
                    and existing.patient_id == patient.id
                    and existing.availability_slot_id == slot_id
                ):
                    return existing
            if _is_active_slot_conflict(exc):
                raise SlotUnavailableError() from exc
            raise
        _trigger_booking_email(patient, appointment)
        return appointment


def _is_active_slot_conflict(error: IntegrityError) -> bool:
    constraint_name = getattr(
        getattr(error.orig, "diag", None), "constraint_name", None
    )
    if constraint_name == "uq_appointments_active_slot":
        return True
    return "appointments.availability_slot_id" in str(error.orig).lower()


def _is_booking_request_conflict(error: IntegrityError) -> bool:
    constraint_name = getattr(
        getattr(error.orig, "diag", None), "constraint_name", None
    )
    if constraint_name == "uq_appointments_booking_request_id":
        return True
    return "appointments.booking_request_id" in str(error.orig).lower()
