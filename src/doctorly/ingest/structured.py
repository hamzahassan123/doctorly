"""Validate the structured catalog files and upsert them into the database.

Every row has a stable key (or test code). Rows that disappear from the
files are deactivated, never deleted, because appointments and audit logs
may still point at them.
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from datetime import time
from pathlib import Path
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from doctorly.models import Branch, Department, Doctor, LabTest, RadiologyService

Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
WEEKDAYS: tuple[Weekday, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
Key = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]*$", max_length=60)]


class DataValidationError(ValueError):
    """The data files are invalid; nothing was written."""


def _split_pipe(value: object) -> object:
    if isinstance(value, str):
        return [item.strip() for item in value.split("|") if item.strip()]
    return value


def _yes_no(value: object) -> object:
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"yes", "true", "1"}:
            return True
        if lowered in {"no", "false", "0"}:
            return False
    return value


PipeList = Annotated[list[str], BeforeValidator(_split_pipe)]
YesNo = Annotated[bool, BeforeValidator(_yes_no)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


def _parse_hours(value: str) -> tuple[time, time] | None:
    """'09:00-21:00' -> (09:00, 21:00); 'closed' -> None."""
    if value.strip().lower() == "closed":
        return None
    start, separator, end = value.partition("-")
    if not separator:
        raise ValueError(f"hours must look like 09:00-21:00 or closed, got {value!r}")
    opens, closes = time.fromisoformat(start.strip()), time.fromisoformat(end.strip())
    if closes <= opens:
        raise ValueError(f"closing time must be after opening time in {value!r}")
    return opens, closes


def _expand_days(spec: str) -> list[Weekday]:
    """'mon-sat' -> [mon, ..., sat]; 'sun' -> [sun]."""
    first, separator, last = spec.strip().lower().partition("-")
    if first not in WEEKDAYS or (separator and last not in WEEKDAYS):
        raise ValueError(f"unknown day range {spec!r}")
    if not separator:
        return [first]  # type: ignore[list-item]
    start, end = WEEKDAYS.index(first), WEEKDAYS.index(last)  # type: ignore[arg-type]
    if end < start:
        raise ValueError(f"day range {spec!r} runs backwards")
    return list(WEEKDAYS[start : end + 1])


class BranchRecord(_Strict):
    key: Key
    name: str = Field(min_length=3, max_length=200)
    short_name: str = Field(min_length=2, max_length=120)
    type: Literal["hospital", "outpatient_centre"]
    is_main: bool = False
    beds: int = Field(ge=0)
    address: str = Field(max_length=300)
    city: str = Field(max_length=80)
    phone: str = Field(max_length=60)
    emergency_phone: str | None = Field(default=None, max_length=60)
    whatsapp: str | None = Field(default=None, max_length=60)
    email: str | None = Field(default=None, max_length=200)
    opd_hours: dict[str, str]
    lab_collection_hours: dict[str, str] = Field(default_factory=dict)
    emergency_24h: bool
    facilities: list[str] = Field(default_factory=list)
    services: list[str] = Field(default_factory=list)

    @field_validator("opd_hours", "lab_collection_hours")
    @classmethod
    def _check_hours(cls, value: dict[str, str]) -> dict[str, str]:
        covered: set[str] = set()
        for days, hours in value.items():
            expanded = _expand_days(days)
            if covered & set(expanded):
                raise ValueError(f"day range {days!r} overlaps another range")
            covered.update(expanded)
            _parse_hours(hours)
        return value

    def opd_hours_on(self, day: Weekday) -> tuple[time, time] | None:
        for days, hours in self.opd_hours.items():
            if day in _expand_days(days):
                return _parse_hours(hours)
        return None


class DepartmentRecord(_Strict):
    key: Key
    name: str = Field(max_length=200)
    specialty: str = Field(max_length=120)
    branches: list[Key] = Field(min_length=1)
    aliases: list[str] = Field(default_factory=list)
    services: list[str] = Field(default_factory=list)


class ScheduleBlock(_Strict):
    branch: Key
    days: list[Weekday] = Field(min_length=1)
    start: time
    end: time
    slot_minutes: int = Field(ge=5, le=120)

    @model_validator(mode="after")
    def _check_times(self) -> ScheduleBlock:
        if self.end <= self.start:
            raise ValueError("schedule end must be after start")
        return self


class DoctorRecord(_Strict):
    key: Key
    display_name: str = Field(min_length=3, max_length=200)
    gender: Literal["female", "male"]
    department: Key
    grade: str = Field(max_length=60)
    title: str = Field(max_length=200)
    qualifications: list[str] = Field(min_length=1)
    experience_years: int = Field(ge=0, le=70)
    languages: list[str] = Field(min_length=1)
    interests: list[str] = Field(default_factory=list)
    fee_pkr: int = Field(gt=0, le=100_000)
    online_consultation: bool
    branches: list[Key] = Field(min_length=1)
    schedule: list[ScheduleBlock] = Field(default_factory=list)


class LabTestRecord(_Strict):
    code: str = Field(pattern=r"^LAB-[A-Z0-9-]+$", max_length=40)
    name: str = Field(max_length=200)
    category: str = Field(max_length=80)
    sample_type: str = Field(max_length=120)
    fasting_required: YesNo
    fasting_hours: int = Field(ge=0, le=24)
    turnaround: str = Field(max_length=80)
    price_pkr: int = Field(gt=0)
    home_collection: YesNo
    branches: PipeList = Field(min_length=1)
    aliases: PipeList = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_fasting(self) -> LabTestRecord:
        if self.fasting_required != (self.fasting_hours > 0):
            raise ValueError("fasting_hours must be > 0 exactly when fasting_required")
        return self


class RadiologyRecord(_Strict):
    code: str = Field(pattern=r"^RAD-[A-Z0-9-]+$", max_length=40)
    name: str = Field(max_length=200)
    modality: str = Field(max_length=60)
    body_part: str = Field(max_length=120)
    contrast: YesNo
    preparation_summary: str
    duration_minutes: int = Field(gt=0, le=480)
    report_turnaround: str = Field(max_length=80)
    appointment_required: YesNo
    price_pkr: int = Field(gt=0)
    branches: PipeList = Field(min_length=1)
    aliases: PipeList = Field(default_factory=list)


@dataclass(frozen=True)
class StructuredData:
    branches: list[BranchRecord]
    departments: list[DepartmentRecord]
    doctors: list[DoctorRecord]
    lab_tests: list[LabTestRecord]
    radiology: list[RadiologyRecord]


def _load_json(path: Path) -> list[dict[str, object]]:
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise DataValidationError(f"{path.name}: invalid JSON ({error})") from error
    if not isinstance(rows, list):
        raise DataValidationError(f"{path.name}: must contain a JSON array")
    return rows


def _load_csv(path: Path) -> list[dict[str, object]]:
    with path.open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
    for line_number, row in enumerate(rows, start=2):
        if None in row or any(value is None for value in row.values()):
            raise DataValidationError(f"{path.name}:{line_number}: wrong number of columns")
    return rows  # type: ignore[return-value]


def _validate_rows(path: Path, rows: list[dict[str, object]], model: type[BaseModel]) -> list:
    records = []
    errors: list[str] = []
    for index, row in enumerate(rows):
        label = row.get("key") or row.get("code") or f"row {index + 1}"
        try:
            records.append(model.model_validate(row))
        except ValidationError as error:
            for detail in error.errors():
                location = ".".join(str(part) for part in detail["loc"])
                errors.append(f"{path.name} [{label}] {location}: {detail['msg']}")
    if errors:
        raise DataValidationError("\n".join(errors))
    return records


def _duplicates(values: list[str]) -> set[str]:
    seen: set[str] = set()
    return {value for value in values if value in seen or seen.add(value)}


def load_structured(directory: Path) -> StructuredData:
    """Read and validate every structured file; raise before any DB write."""
    paths = {
        "branches": directory / "branches.json",
        "departments": directory / "departments.json",
        "doctors": directory / "doctors.json",
        "lab_tests": directory / "lab_tests.csv",
        "radiology": directory / "radiology_services.csv",
    }
    missing = [path.name for path in paths.values() if not path.is_file()]
    if missing:
        raise DataValidationError(f"missing files in {directory}: {missing}")

    data = StructuredData(
        branches=_validate_rows(paths["branches"], _load_json(paths["branches"]), BranchRecord),
        departments=_validate_rows(
            paths["departments"], _load_json(paths["departments"]), DepartmentRecord
        ),
        doctors=_validate_rows(paths["doctors"], _load_json(paths["doctors"]), DoctorRecord),
        lab_tests=_validate_rows(paths["lab_tests"], _load_csv(paths["lab_tests"]), LabTestRecord),
        radiology=_validate_rows(
            paths["radiology"], _load_csv(paths["radiology"]), RadiologyRecord
        ),
    )
    _check_references(data)
    return data


def _check_references(data: StructuredData) -> None:
    errors: list[str] = []
    for label, values in (
        ("branch key", [b.key for b in data.branches]),
        ("department key", [d.key for d in data.departments]),
        ("department specialty", [d.specialty for d in data.departments]),
        ("doctor key", [d.key for d in data.doctors]),
        ("doctor name", [d.display_name for d in data.doctors]),
        ("lab test code", [t.code for t in data.lab_tests]),
        ("radiology code", [r.code for r in data.radiology]),
    ):
        for duplicate in sorted(_duplicates(values)):
            errors.append(f"duplicate {label}: {duplicate}")

    branches = {branch.key: branch for branch in data.branches}
    departments = {department.key: department for department in data.departments}
    for department in data.departments:
        for key in department.branches:
            if key not in branches:
                errors.append(f"department {department.key}: unknown branch {key}")
    for doctor in data.doctors:
        department = departments.get(doctor.department)
        if department is None:
            errors.append(f"doctor {doctor.key}: unknown department {doctor.department}")
        for key in doctor.branches:
            if key not in branches:
                errors.append(f"doctor {doctor.key}: unknown branch {key}")
            elif department is not None and key not in department.branches:
                errors.append(
                    f"doctor {doctor.key}: {department.key} is not offered at {key}"
                )
        for block in doctor.schedule:
            if block.branch not in doctor.branches:
                errors.append(
                    f"doctor {doctor.key}: schedule uses {block.branch}, "
                    "which is not in the doctor's branches"
                )
                continue
            branch = branches.get(block.branch)
            if branch is None:
                continue
            for day in block.days:
                hours = branch.opd_hours_on(day)
                if hours is None:
                    errors.append(f"doctor {doctor.key}: {block.branch} OPD is closed on {day}")
                elif block.start < hours[0] or block.end > hours[1]:
                    errors.append(
                        f"doctor {doctor.key}: {day} {block.start:%H:%M}-{block.end:%H:%M} "
                        f"is outside {block.branch} OPD hours "
                        f"{hours[0]:%H:%M}-{hours[1]:%H:%M}"
                    )
    for label, rows in (("lab test", data.lab_tests), ("radiology", data.radiology)):
        for row in rows:
            for key in row.branches:
                if key not in branches:
                    errors.append(f"{label} {row.code}: unknown branch {key}")
    if errors:
        raise DataValidationError("\n".join(errors))


def _apply(row: object, values: dict[str, object]) -> bool:
    """Set attributes; return True when anything changed."""
    changed = False
    for name, value in values.items():
        if getattr(row, name) != value:
            setattr(row, name, value)
            changed = True
    return changed


def _upsert(
    session: Session,
    model: type,
    key_attr: str,
    records: dict[str, dict[str, object]],
) -> dict[str, int]:
    """Insert or update rows by key; deactivate rows whose key is gone."""
    existing = {
        getattr(row, key_attr): row for row in session.scalars(select(model)).all()
    }
    counts = {"created": 0, "updated": 0, "deactivated": 0}
    for key, values in records.items():
        row = existing.get(key)
        if row is None:
            session.add(model(**{key_attr: key, **values, "is_active": True}))
            counts["created"] += 1
        elif _apply(row, {**values, "is_active": True}):
            counts["updated"] += 1
    for key, row in existing.items():
        if key not in records and row.is_active:
            row.is_active = False
            counts["deactivated"] += 1
    session.flush()
    return counts


def _schedule_json(blocks: list[ScheduleBlock]) -> list[dict[str, object]]:
    return [
        {
            "branch": block.branch,
            "days": list(block.days),
            "start": block.start.strftime("%H:%M"),
            "end": block.end.strftime("%H:%M"),
            "slot_minutes": block.slot_minutes,
        }
        for block in blocks
    ]


def upsert_structured(session: Session, data: StructuredData) -> dict[str, dict[str, int]]:
    counts: dict[str, dict[str, int]] = {}
    counts["branches"] = _upsert(
        session,
        Branch,
        "key",
        {
            b.key: {
                "name": b.name,
                "short_name": b.short_name,
                "branch_type": b.type,
                "is_main": b.is_main,
                "beds": b.beds,
                "address": b.address,
                "city": b.city,
                "phone": b.phone,
                "emergency_phone": b.emergency_phone,
                "whatsapp": b.whatsapp,
                "email": b.email,
                "opd_hours": b.opd_hours,
                "lab_collection_hours": b.lab_collection_hours,
                "emergency_24h": b.emergency_24h,
                "facilities": b.facilities,
                "services": b.services,
            }
            for b in data.branches
        },
    )
    counts["departments"] = _upsert(
        session,
        Department,
        "key",
        {
            d.key: {
                "name": d.name,
                "specialty": d.specialty,
                "branch_keys": d.branches,
                "aliases": d.aliases,
                "services": d.services,
            }
            for d in data.departments
        },
    )
    counts["lab_tests"] = _upsert(
        session,
        LabTest,
        "code",
        {
            t.code: {
                "name": t.name,
                "category": t.category,
                "sample_type": t.sample_type,
                "fasting_required": t.fasting_required,
                "fasting_hours": t.fasting_hours,
                "turnaround": t.turnaround,
                "price_pkr": t.price_pkr,
                "home_collection": t.home_collection,
                "branch_keys": t.branches,
                "aliases": t.aliases,
            }
            for t in data.lab_tests
        },
    )
    counts["radiology_services"] = _upsert(
        session,
        RadiologyService,
        "code",
        {
            r.code: {
                "name": r.name,
                "modality": r.modality,
                "body_part": r.body_part,
                "contrast": r.contrast,
                "preparation_summary": r.preparation_summary,
                "duration_minutes": r.duration_minutes,
                "report_turnaround": r.report_turnaround,
                "appointment_required": r.appointment_required,
                "price_pkr": r.price_pkr,
                "branch_keys": r.branches,
                "aliases": r.aliases,
            }
            for r in data.radiology
        },
    )
    counts["doctors"] = _upsert_doctors(session, data)
    return counts


def _upsert_doctors(session: Session, data: StructuredData) -> dict[str, int]:
    branches = {b.key: b for b in session.scalars(select(Branch)).all()}
    departments = {d.key: d for d in session.scalars(select(Department)).all()}
    doctors = list(session.scalars(select(Doctor)).all())
    by_key = {doctor.key: doctor for doctor in doctors if doctor.key}
    # Doctors created before the loader existed (old seed script) have no
    # key; adopt them by exact name so their slots and appointments carry on.
    unkeyed_by_name = {
        doctor.display_name.casefold(): doctor for doctor in doctors if not doctor.key
    }
    counts = {"created": 0, "updated": 0, "deactivated": 0, "adopted": 0}
    wanted: set[str] = set()
    for record in data.doctors:
        wanted.add(record.key)
        department = departments[record.department]
        values: dict[str, object] = {
            "display_name": record.display_name,
            "specialty": department.specialty,
            "department_id": department.id,
            "grade": record.grade,
            "title": record.title,
            "gender": record.gender,
            "experience_years": record.experience_years,
            "fee_pkr": record.fee_pkr,
            "online_consultation": record.online_consultation,
            "qualifications": record.qualifications,
            "languages": record.languages,
            "interests": record.interests,
            "schedule": _schedule_json(record.schedule),
            "is_active": True,
        }
        doctor = by_key.get(record.key)
        if doctor is None:
            doctor = unkeyed_by_name.pop(record.display_name.casefold(), None)
            if doctor is not None:
                doctor.key = record.key
                counts["adopted"] += 1
        branch_rows = [branches[key] for key in sorted(record.branches)]
        if doctor is None:
            session.add(Doctor(key=record.key, branches=branch_rows, **values))
            counts["created"] += 1
            continue
        changed = _apply(doctor, values)
        if sorted(b.key for b in doctor.branches) != [b.key for b in branch_rows]:
            doctor.branches = branch_rows
            changed = True
        if changed:
            counts["updated"] += 1
    for key, doctor in by_key.items():
        if key not in wanted and doctor.is_active:
            doctor.is_active = False
            counts["deactivated"] += 1
    session.flush()
    return counts
