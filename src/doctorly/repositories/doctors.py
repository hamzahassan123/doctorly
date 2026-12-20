from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from doctorly.models import Branch, Doctor, LabTest, RadiologyService


class DoctorRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def list_active(self) -> list[Doctor]:
        return list(
            self.session.scalars(
                select(Doctor)
                .options(selectinload(Doctor.branches))
                .where(Doctor.is_active.is_(True))
                .order_by(Doctor.specialty, Doctor.display_name)
            ).all()
        )


class CatalogRepository:
    """Read-only access to the hospital catalogs loaded from data files."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def active_branches(self) -> list[Branch]:
        return list(
            self.session.scalars(
                select(Branch)
                .where(Branch.is_active.is_(True))
                .order_by(Branch.is_main.desc(), Branch.key)
            ).all()
        )

    def active_lab_tests(self) -> list[LabTest]:
        return list(
            self.session.scalars(
                select(LabTest).where(LabTest.is_active.is_(True)).order_by(LabTest.code)
            ).all()
        )

    def active_radiology_services(self) -> list[RadiologyService]:
        return list(
            self.session.scalars(
                select(RadiologyService)
                .where(RadiologyService.is_active.is_(True))
                .order_by(RadiologyService.code)
            ).all()
        )
