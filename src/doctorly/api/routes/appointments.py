from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from doctorly.core.security import require_patient
from doctorly.db.session import get_session
from doctorly.models import Appointment, AppointmentStatus, User
from doctorly.repositories.appointments import AppointmentRepository
from doctorly.schemas.appointments import (
    AppointmentCreate,
    AppointmentRead,
    AppointmentReschedule,
)
from doctorly.services.booking import BookingService
from doctorly.services.errors import (
    AppointmentNotChangeableError,
    AppointmentNotFoundError,
    SlotUnavailableError,
)
from doctorly.services.patient_appointments import PatientAppointmentService

router = APIRouter(prefix="/appointments", tags=["appointments"])


@router.post(
    "",
    response_model=AppointmentRead,
    status_code=status.HTTP_201_CREATED,
)
def book_appointment(
    request: AppointmentCreate,
    patient: User = Depends(require_patient),
    session: Session = Depends(get_session),
) -> Appointment:
    try:
        return BookingService(session).book(patient, request.availability_slot_id)
    except SlotUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The requested appointment slot is unavailable",
        ) from exc
    except PermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="A patient profile is required to book appointments",
        ) from exc


@router.get("", response_model=list[AppointmentRead])
def list_my_appointments(
    status_filter: AppointmentStatus | None = Query(default=None, alias="status"),
    when: Literal["all", "upcoming", "past"] = "all",
    patient: User = Depends(require_patient),
    session: Session = Depends(get_session),
) -> list[Appointment]:
    return AppointmentRepository(session).get_for_patient(
        patient.id,
        statuses=(status_filter,) if status_filter else None,
        upcoming_only=when == "upcoming",
        past_only=when == "past",
    )


def _change_error(exc: Exception) -> HTTPException:
    if isinstance(exc, AppointmentNotFoundError):
        return HTTPException(status_code=404, detail="Appointment not found")
    if isinstance(exc, AppointmentNotChangeableError):
        return HTTPException(
            status_code=409,
            detail="Only upcoming, active appointments can be changed",
        )
    return HTTPException(
        status_code=409, detail="The requested appointment slot is unavailable"
    )


@router.post("/{appointment_id}/cancel", response_model=AppointmentRead)
def cancel_appointment(
    appointment_id: UUID,
    patient: User = Depends(require_patient),
    session: Session = Depends(get_session),
) -> Appointment:
    try:
        return PatientAppointmentService(session).cancel(patient, appointment_id)
    except (AppointmentNotFoundError, AppointmentNotChangeableError) as exc:
        raise _change_error(exc) from exc


@router.post("/{appointment_id}/reschedule", response_model=AppointmentRead)
def reschedule_appointment(
    appointment_id: UUID,
    request: AppointmentReschedule,
    patient: User = Depends(require_patient),
    session: Session = Depends(get_session),
) -> Appointment:
    try:
        return PatientAppointmentService(session).reschedule(
            patient, appointment_id, request.availability_slot_id
        )
    except (
        AppointmentNotFoundError,
        AppointmentNotChangeableError,
        SlotUnavailableError,
    ) as exc:
        raise _change_error(exc) from exc
