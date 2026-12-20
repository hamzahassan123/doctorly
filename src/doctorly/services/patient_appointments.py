"""Patient-initiated changes to their own appointments: cancel and reschedule.

Used by both the REST API and the chat agent, so the rules live in one
place: a patient can only change their own appointment, only while it is
active (pending or confirmed) and still in the future. Every change writes
an audit log entry naming the channel it came from.
"""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from doctorly.models import Appointment, AppointmentStatus, AuditLog, User, UserRole
from doctorly.repositories.appointments import ACTIVE_STATUSES, AppointmentRepository
from doctorly.services.booking import (
    _is_active_slot_conflict,
    _is_booking_request_conflict,
    _trigger_booking_email,
)
from doctorly.services.errors import (
    AppointmentNotChangeableError,
    AppointmentNotFoundError,
    SlotUnavailableError,
)


class PatientAppointmentService:
    def __init__(self, session: Session) -> None:
        self.session = session
        self.appointments = AppointmentRepository(session)

    def get_owned(self, patient: User, appointment_id: UUID) -> Appointment:
        if patient.role != UserRole.PATIENT:
            raise AppointmentNotFoundError()
        appointment = self.appointments.get_for_patient_by_id(patient.id, appointment_id)
        if appointment is None:
            raise AppointmentNotFoundError()
        return appointment

    def get_changeable(
        self, patient: User, appointment_id: UUID, *, now: datetime | None = None
    ) -> Appointment:
        """The patient's appointment, if it can still be cancelled or moved."""
        appointment = self.get_owned(patient, appointment_id)
        current_time = now or datetime.now(UTC)
        if (
            appointment.status not in ACTIVE_STATUSES
            or appointment.availability_slot.starts_at <= current_time
        ):
            raise AppointmentNotChangeableError()
        return appointment

    def cancel(
        self, patient: User, appointment_id: UUID, *, channel: str = "api"
    ) -> Appointment:
        appointment = self.get_owned(patient, appointment_id)
        if appointment.status == AppointmentStatus.CANCELLED:
            # Idempotent: a repeated cancel (retry, double click) is not an error.
            return appointment
        appointment = self.get_changeable(patient, appointment_id)
        previous_status = appointment.status
        appointment.status = AppointmentStatus.CANCELLED
        self.session.add(
            AuditLog(
                actor_user_id=patient.id,
                target_type="appointment",
                target_id=appointment.id,
                action="patient_cancelled",
                details={"channel": channel, "previous_status": previous_status.value},
            )
        )
        self.session.commit()
        return appointment

    def reschedule(
        self,
        patient: User,
        appointment_id: UUID,
        new_slot_id: UUID,
        *,
        request_id: UUID | None = None,
        channel: str = "api",
    ) -> Appointment:
        """Move an appointment to another open slot; returns the new appointment.

        The old appointment is cancelled and a new confirmed one is created in
        the same transaction, so a slot conflict leaves the original intact.
        ``request_id`` makes a retried reschedule return the first result.
        """
        if request_id is not None:
            existing = self.appointments.get_by_booking_request_id(request_id)
            if existing is not None:
                if (
                    existing.patient_id != patient.id
                    or existing.availability_slot_id != new_slot_id
                ):
                    raise SlotUnavailableError()
                return existing

        original = self.get_changeable(patient, appointment_id)
        if original.availability_slot_id == new_slot_id:
            raise SlotUnavailableError()
        slot = self.appointments.get_available_slot(new_slot_id)
        if slot is None:
            raise SlotUnavailableError()

        original.status = AppointmentStatus.CANCELLED
        replacement = self.appointments.create_appointment(patient.id, new_slot_id)
        replacement.booking_request_id = request_id
        replacement.availability_slot = slot
        # A reschedule is the same visit at a new time: keep any staff flag.
        replacement.is_flagged = original.is_flagged
        replacement.flag_reason = original.flag_reason
        try:
            self.session.flush()
            self.session.add_all(
                [
                    AuditLog(
                        actor_user_id=patient.id,
                        target_type="appointment",
                        target_id=original.id,
                        action="patient_rescheduled",
                        details={
                            "channel": channel,
                            "new_appointment_id": str(replacement.id),
                        },
                    ),
                    AuditLog(
                        actor_user_id=patient.id,
                        target_type="appointment",
                        target_id=replacement.id,
                        action="patient_rescheduled_from",
                        details={
                            "channel": channel,
                            "previous_appointment_id": str(original.id),
                        },
                    ),
                ]
            )
            self.session.commit()
        except IntegrityError as exc:
            self.session.rollback()
            if request_id is not None and _is_booking_request_conflict(exc):
                existing = self.appointments.get_by_booking_request_id(request_id)
                if (
                    existing is not None
                    and existing.patient_id == patient.id
                    and existing.availability_slot_id == new_slot_id
                ):
                    return existing
            if _is_active_slot_conflict(exc):
                raise SlotUnavailableError() from exc
            raise
        _trigger_booking_email(patient, replacement)
        return replacement
