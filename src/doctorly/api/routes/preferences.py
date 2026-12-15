from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from doctorly.core.security import require_patient
from doctorly.db.session import get_session
from doctorly.models import User, UserMemory

router = APIRouter(prefix="/preferences", tags=["preferences"])

_ALLOWED_KEYS = {
    "preferred_doctor",
    "preferred_time_of_day",
    "preferred_language",
}


@router.get("")
def list_my_preferences(
    patient: User = Depends(require_patient),
    session: Session = Depends(get_session),
) -> dict[str, str]:
    rows = session.scalars(
        select(UserMemory).where(UserMemory.patient_id == patient.id)
    ).all()
    return {row.key: row.value for row in rows}


@router.delete("/{key}", status_code=status.HTTP_204_NO_CONTENT)
def delete_my_preference(
    key: str,
    patient: User = Depends(require_patient),
    session: Session = Depends(get_session),
) -> None:
    if key not in _ALLOWED_KEYS:
        raise HTTPException(status_code=404, detail="Preference not found")
    result = session.execute(
        delete(UserMemory).where(
            UserMemory.patient_id == patient.id,
            UserMemory.key == key,
        )
    )
    session.commit()
    if result.rowcount == 0:
        raise HTTPException(status_code=404, detail="Preference not found")


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
def delete_all_my_preferences(
    patient: User = Depends(require_patient),
    session: Session = Depends(get_session),
) -> None:
    session.execute(delete(UserMemory).where(UserMemory.patient_id == patient.id))
    session.commit()
