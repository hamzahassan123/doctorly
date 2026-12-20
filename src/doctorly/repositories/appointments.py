from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload, selectinload

from doctorly.models import (
    Appointment,
    AppointmentStatus,
    AvailabilitySlot,
    Branch,
    Doctor,
)

ACTIVE_STATUSES = (
    AppointmentStatus.PENDING_APPROVAL,
    AppointmentStatus.CONFIRMED,
)


class AppointmentRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def get_available_slots(
        self,
        *,
        doctor_id: UUID | None = None,
        specialty: str | None = None,
        doctor_name: str | None = None,
        branch_key: str | None = None,
        starts_after: datetime | None = None,
        starts_before: datetime | None = None,
        limit: int | None = None,
        now: datetime | None = None,
    ) -> list[AvailabilitySlot]:
        current_time = now or datetime.now(UTC)
        occupied = (
            select(Appointment.id)
            .where(
                Appointment.availability_slot_id == AvailabilitySlot.id,
                Appointment.status.in_(ACTIVE_STATUSES),
            )
            .exists()
        )
        query = (
            select(AvailabilitySlot)
            .options(
                joinedload(AvailabilitySlot.doctor),
                joinedload(AvailabilitySlot.branch),
            )
            .join(Doctor)
            .where(
                Doctor.is_active.is_(True),
                AvailabilitySlot.starts_at > current_time,
                ~occupied,
            )
            .order_by(AvailabilitySlot.starts_at)
        )
        if branch_key:
            query = query.where(AvailabilitySlot.branch.has(Branch.key == branch_key))
        if doctor_id is not None:
            query = query.where(AvailabilitySlot.doctor_id == doctor_id)
        if specialty:
            query = query.where(Doctor.specialty.ilike(f"%{specialty.strip()}%"))
        if doctor_name:
            query = query.where(Doctor.display_name.ilike(f"%{doctor_name.strip()}%"))
        if starts_after is not None:
            query = query.where(AvailabilitySlot.starts_at >= starts_after)
        if starts_before is not None:
            query = query.where(AvailabilitySlot.starts_at < starts_before)
        if limit is not None:
            query = query.limit(limit)
        return list(self.session.scalars(query).all())

    def get_available_slot(
        self, slot_id: UUID, *, now: datetime | None = None
    ) -> AvailabilitySlot | None:
        current_time = now or datetime.now(UTC)
        occupied = (
            select(Appointment.id)
            .where(
                Appointment.availability_slot_id == AvailabilitySlot.id,
                Appointment.status.in_(ACTIVE_STATUSES),
            )
            .exists()
        )
        return self.session.scalar(
            select(AvailabilitySlot)
            .join(Doctor)
            .where(
                AvailabilitySlot.id == slot_id,
                AvailabilitySlot.starts_at > current_time,
                Doctor.is_active.is_(True),
                ~occupied,
            )
        )

    def check_conflicts(self, slot_id: UUID) -> bool:
        return (
            self.session.scalar(
                select(
                    select(Appointment.id)
                    .where(
                        Appointment.availability_slot_id == slot_id,
                        Appointment.status.in_(ACTIVE_STATUSES),
                    )
                    .exists()
                )
            )
            is True
        )

    def create_appointment(self, patient_id: UUID, slot_id: UUID) -> Appointment:
        appointment = Appointment(
            patient_id=patient_id,
            availability_slot_id=slot_id,
            status=AppointmentStatus.CONFIRMED,
        )
        self.session.add(appointment)
        return appointment

    def get_by_booking_request_id(
        self, booking_request_id: UUID
    ) -> Appointment | None:
        return self.session.scalar(
            select(Appointment)
            .options(selectinload(Appointment.availability_slot))
            .where(Appointment.booking_request_id == booking_request_id)
        )

    def get_for_patient(
        self,
        patient_id: UUID,
        *,
        statuses: tuple[AppointmentStatus, ...] | None = None,
        upcoming_only: bool = False,
        past_only: bool = False,
        now: datetime | None = None,
    ) -> list[Appointment]:
        """A patient's appointments with slot and doctor loaded.

        Unfiltered lists keep the newest booking first. Upcoming lists are in
        visit order (soonest first); past lists are most recent visit first.
        """
        current_time = now or datetime.now(UTC)
        query = (
            select(Appointment)
            .join(Appointment.availability_slot)
            .options(
                selectinload(Appointment.availability_slot).joinedload(
                    AvailabilitySlot.doctor
                )
            )
            .where(Appointment.patient_id == patient_id)
        )
        if statuses:
            query = query.where(Appointment.status.in_(statuses))
        if upcoming_only:
            query = query.where(AvailabilitySlot.starts_at > current_time).order_by(
                AvailabilitySlot.starts_at
            )
        elif past_only:
            query = query.where(AvailabilitySlot.starts_at <= current_time).order_by(
                AvailabilitySlot.starts_at.desc()
            )
        else:
            query = query.order_by(Appointment.created_at.desc())
        return list(self.session.scalars(query).all())

    def get_for_patient_by_id(
        self, patient_id: UUID, appointment_id: UUID
    ) -> Appointment | None:
        """One appointment, only when it belongs to the patient."""
        return self.session.scalar(
            select(Appointment)
            .options(
                selectinload(Appointment.availability_slot).joinedload(
                    AvailabilitySlot.doctor
                )
            )
            .where(
                Appointment.id == appointment_id,
                Appointment.patient_id == patient_id,
            )
        )

    def count_bookings_since(
        self, patient_id: UUID, since: datetime, *, through: datetime
    ) -> int:
        return int(
            self.session.scalar(
                select(func.count(Appointment.id)).where(
                    Appointment.patient_id == patient_id,
                    Appointment.created_at >= since,
                    Appointment.created_at <= through,
                )
            )
            or 0
        )

    def get_all(self, *, flagged_only: bool = False) -> list[Appointment]:
        query = (
            select(Appointment)
            .options(
                selectinload(Appointment.availability_slot).joinedload(
                    AvailabilitySlot.doctor
                ),
                selectinload(Appointment.patient_profile),
            )
            .order_by(Appointment.created_at.desc())
        )
        if flagged_only:
            query = query.where(Appointment.is_flagged.is_(True))
        return list(self.session.scalars(query).all())

    def get_by_id(self, appointment_id: UUID) -> Appointment | None:
        return self.session.scalar(
            select(Appointment)
            .options(
                selectinload(Appointment.availability_slot).joinedload(
                    AvailabilitySlot.doctor
                ),
                selectinload(Appointment.patient_profile),
            )
            .where(Appointment.id == appointment_id)
        )
