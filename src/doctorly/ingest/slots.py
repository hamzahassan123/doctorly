"""Expand doctors' weekly schedule templates into availability slots.

Only doctors managed by the loader (those with a `key`) are touched. For
each of them the future slots are made to match the template over a
rolling window: missing slots are added, and slots the template no longer
produces are deleted unless an appointment (of any status) points at them.
Re-running is safe and rolls the window forward.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from doctorly.models import Appointment, AvailabilitySlot, Branch, Doctor

_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

SlotKey = tuple[datetime, datetime]


def planned_slots(
    schedule: list[dict[str, object]],
    *,
    first_day: date,
    days: int,
    timezone: ZoneInfo,
    not_before: datetime,
) -> dict[SlotKey, str]:
    """Map (starts_at, ends_at) in UTC to branch key for the template."""
    planned: dict[SlotKey, str] = {}
    for offset in range(days):
        day = first_day + timedelta(days=offset)
        weekday = _WEEKDAYS[day.weekday()]
        for block in schedule:
            if weekday not in block["days"]:  # type: ignore[operator]
                continue
            step = timedelta(minutes=int(block["slot_minutes"]))  # type: ignore[arg-type]
            cursor = datetime.combine(day, time.fromisoformat(str(block["start"])), tzinfo=timezone)
            block_end = datetime.combine(day, time.fromisoformat(str(block["end"])), tzinfo=timezone)
            while cursor + step <= block_end:
                starts_at = cursor.astimezone(UTC)
                if starts_at > not_before:
                    planned[(starts_at, (cursor + step).astimezone(UTC))] = str(block["branch"])
                cursor += step
    return planned


def sync_slots(
    session: Session,
    *,
    weeks: int,
    timezone: ZoneInfo,
    now: datetime | None = None,
) -> dict[str, int]:
    if weeks < 1:
        raise ValueError("weeks must be at least 1")
    current = (now or datetime.now(UTC)).astimezone(UTC)
    first_day = current.astimezone(timezone).date()
    branch_ids: dict[str, UUID] = {
        branch.key: branch.id for branch in session.scalars(select(Branch)).all()
    }
    counts = {"created": 0, "deleted": 0, "kept_with_appointments": 0, "unchanged": 0}

    doctors = session.scalars(select(Doctor).where(Doctor.key.is_not(None))).all()
    for doctor in doctors:
        planned = (
            planned_slots(
                doctor.schedule,
                first_day=first_day,
                days=weeks * 7,
                timezone=timezone,
                not_before=current,
            )
            if doctor.is_active
            else {}
        )
        existing = session.scalars(
            select(AvailabilitySlot).where(
                AvailabilitySlot.doctor_id == doctor.id,
                AvailabilitySlot.starts_at > current,
            )
        ).all()
        booked_slot_ids = set(
            session.scalars(
                select(Appointment.availability_slot_id).where(
                    Appointment.availability_slot_id.in_([slot.id for slot in existing])
                )
            ).all()
        ) if existing else set()

        seen: set[SlotKey] = set()
        kept_booked: list[SlotKey] = []
        for slot in existing:
            key = (slot.starts_at, slot.ends_at)
            if key in planned:
                seen.add(key)
                branch_id = branch_ids.get(planned[key])
                if slot.branch_id != branch_id and slot.id not in booked_slot_ids:
                    slot.branch_id = branch_id
                counts["unchanged"] += 1
            elif slot.id in booked_slot_ids:
                kept_booked.append(key)
                counts["kept_with_appointments"] += 1
            else:
                session.delete(slot)
                counts["deleted"] += 1
        for (starts_at, ends_at), branch_key in sorted(planned.items()):
            if (starts_at, ends_at) in seen:
                continue
            # A changed template must not create a free slot overlapping a
            # booked one that was kept: the doctor would be double-booked.
            if any(starts_at < end and start < ends_at for start, end in kept_booked):
                counts["skipped_overlap"] = counts.get("skipped_overlap", 0) + 1
                continue
            session.add(
                AvailabilitySlot(
                    doctor_id=doctor.id,
                    branch_id=branch_ids.get(branch_key),
                    starts_at=starts_at,
                    ends_at=ends_at,
                )
            )
            counts["created"] += 1
    session.flush()
    return counts
