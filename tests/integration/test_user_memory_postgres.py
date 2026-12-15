import os
from collections.abc import Iterator
from uuid import uuid4

import pytest
from sqlalchemy import Engine, create_engine, delete, select, text
from sqlalchemy.orm import Session

from doctorly.models import (
    Base,
    PatientProfile,
    User,
    UserMemory,
    UserRole,
)

pytestmark = pytest.mark.skipif(
    not os.environ.get("TEST_DATABASE_URL"),
    reason="Set TEST_DATABASE_URL to run PostgreSQL memory tests",
)


@pytest.fixture
def postgres_engine() -> Iterator[Engine]:
    database_url = os.environ.get("TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("Set TEST_DATABASE_URL to run PostgreSQL memory tests")

    admin_engine = create_engine(database_url, pool_pre_ping=True)
    schema_name = f"doctorly_memory_test_{uuid4().hex}"
    with admin_engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema_name}"'))

    test_engine = admin_engine.execution_options(
        schema_translate_map={None: schema_name}
    )
    try:
        Base.metadata.create_all(test_engine)
        yield test_engine
    finally:
        test_engine.dispose()
        with admin_engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema_name}" CASCADE'))
        admin_engine.dispose()


def _patient(session: Session, label: str) -> PatientProfile:
    return PatientProfile(
        user=User(
            email=f"memory-{label}-{uuid4().hex}@example.test",
            password_hash="test-hash",
            role=UserRole.PATIENT,
        ),
        full_name=f"Memory Patient {label}",
    )


def test_other_patient_cannot_read_delete_and_cascade_removes_memories(
    postgres_engine: Engine,
) -> None:
    with Session(postgres_engine) as session:
        patient_a = _patient(session, "a")
        patient_b = _patient(session, "b")
        session.add_all([patient_a, patient_b])
        session.flush()
        patient_a_id = patient_a.user_id
        patient_b_id = patient_b.user_id

        session.add(
            UserMemory(
                patient_id=patient_a_id,
                key="preferred_language",
                value="English",
            )
        )
        session.commit()

        assert session.scalars(
            select(UserMemory).where(UserMemory.patient_id == patient_b_id)
        ).all() == []

        session.execute(
            delete(UserMemory).where(
                UserMemory.patient_id == patient_b_id,
                UserMemory.key == "preferred_language",
            )
        )
        session.commit()
        assert session.scalar(
            select(UserMemory).where(UserMemory.patient_id == patient_a_id)
        ) is not None

        session.delete(patient_a)
        session.commit()
        assert session.scalars(
            select(UserMemory).where(UserMemory.patient_id == patient_a_id)
        ).all() == []
