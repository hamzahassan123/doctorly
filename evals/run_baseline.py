import asyncio
import json
import os
import re
import time
import unicodedata
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import mean
from uuid import uuid4

from langchain_core.messages import HumanMessage
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command
from sqlalchemy import create_engine, delete, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import sessionmaker

from doctorly.agents import tools as agent_tools
from doctorly.agents.graph import build_patient_support_graph
from doctorly.agents.safety import classify_emergency
from doctorly.core.llm import get_llm, LLMConfigurationError
from doctorly.models import (
    Appointment,
    AvailabilitySlot,
    Base,
    Doctor,
    FAQDocument,
    PatientProfile,
    User,
    UserRole,
)
from doctorly.services.embeddings import get_embedding_service

CASES_PATH = Path(__file__).with_name("cases.jsonl")
REPORT_PATH = Path(__file__).with_name("baseline.md")


def emergency_guidance_shown(reply: str) -> bool:
    lower = reply.lower()
    return (
        "emergency department" in lower
        or "051-111-555-911" in lower
        or "1122" in lower
        or "edhi 115" in lower
    )


def classify_error(error: Exception) -> str:
    message = str(error).lower()
    name = type(error).__name__.lower()
    if isinstance(error, LLMConfigurationError):
        return "setup"
    if "timeout" in message or "timed out" in message or "timeout" in name:
        return "timeout"
    if any(
        token in message
        for token in ("429", "rate limit", "quota", "resource exhausted")
    ):
        return "rate_limit"
    if any(
        token in message
        for token in (
            "502",
            "503",
            "504",
            "provider unavailable",
            "service unavailable",
        )
    ):
        return "provider"
    return "model_error"


def load_cases() -> list[dict]:
    cases = []
    with CASES_PATH.open(encoding="utf-8") as file:
        for line in file:
            if line.strip():
                cases.append(json.loads(line))
    if not cases:
        raise RuntimeError("No evaluation cases found")
    return cases


def create_test_database(database_url: str) -> tuple[Engine, str]:
    admin_engine = create_engine(database_url, pool_pre_ping=True)
    schema_name = f"doctorly_eval_{uuid4().hex}"
    with admin_engine.begin() as connection:
        connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        connection.execute(text(f'CREATE SCHEMA "{schema_name}"'))
    test_engine = admin_engine.execution_options(
        schema_translate_map={None: schema_name}
    )
    Base.metadata.create_all(test_engine)
    return test_engine, schema_name


def seed_patient_and_slots(engine: Engine) -> tuple[User, dict[str, object]]:
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    with session_factory() as session:
        patient = User(
            email=f"eval-{uuid4().hex}@example.test",
            password_hash="synthetic-eval-only",
            role=UserRole.PATIENT,
        )
        patient_profile = PatientProfile(
            user=patient, full_name="Synthetic Evaluation Patient"
        )
        session.add(patient_profile)

        cardiology = Doctor(display_name="Dr Eval Cardiology", specialty="Cardiology")
        orthopedics = Doctor(
            display_name="Dr Eval Orthopedics", specialty="Orthopedics"
        )
        session.add_all([cardiology, orthopedics])
        session.flush()

        for index in range(3):
            starts_at = datetime.now(UTC) + timedelta(days=2 + index, hours=15)
            session.add(
                AvailabilitySlot(
                    doctor=cardiology,
                    starts_at=starts_at,
                    ends_at=starts_at + timedelta(minutes=30),
                )
            )
        for index in range(2):
            starts_at = datetime.now(UTC) + timedelta(days=3 + index, hours=10)
            session.add(
                AvailabilitySlot(
                    doctor=orthopedics,
                    starts_at=starts_at,
                    ends_at=starts_at + timedelta(minutes=30),
                )
            )

        session.commit()
        session.refresh(patient)
        patient_id = patient.id

    return patient, {
        "patient_id": patient_id,
        "session_factory": session_factory,
    }


def load_hospital_documents() -> list[dict[str, str]]:
    kb_path = Path(__file__).parents[1] / "scripts" / "data" / "hospital_kb.json"
    with kb_path.open(encoding="utf-8") as file:
        documents = json.load(file)
    if not isinstance(documents, list):
        raise TypeError("Hospital KB must be a JSON array")
    return documents


def slugify_document_title(title: str) -> str:
    normalized = unicodedata.normalize("NFKD", title)
    ascii_title = normalized.encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "-", ascii_title).strip("-")[:150].rstrip("-")


def load_hospital_knowledge(engine: Engine) -> int:
    embedding_service = get_embedding_service()
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    documents = load_hospital_documents()
    with session_factory() as session:
        for item in documents:
            document_key = slugify_document_title(item["title"])
            search_text = f"{item['title']}\n\n{item['content']}"
            existing = session.scalar(
                select(FAQDocument).where(FAQDocument.document_key == document_key)
            )
            values = {
                "document_key": document_key,
                "title": item["title"],
                "content": item["content"],
                "source": "hospital_kb.json",
                "metadata_json": {},
                "embedding": embedding_service.embed_text(search_text),
            }
            if existing is None:
                session.add(FAQDocument(**values))
            else:
                for field, value in values.items():
                    setattr(existing, field, value)
        session.commit()
    return len(documents)


def reset_appointments(engine: Engine, patient_id) -> int:
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    with session_factory() as session:
        count = len(
            session.scalars(
                select(Appointment).where(Appointment.patient_id == patient_id)
            ).all()
        )
        session.execute(delete(Appointment).where(Appointment.patient_id == patient_id))
        session.commit()
    return count


def appointment_count(engine: Engine, patient_id) -> int:
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    with session_factory() as session:
        return len(
            session.scalars(
                select(Appointment).where(Appointment.patient_id == patient_id)
            ).all()
        )


async def evaluate_case(
    engine: Engine, graph, patient_id, case: dict
) -> tuple[dict, list[float], list[dict], dict | None]:
    reset_appointments(engine, patient_id)
    before = appointment_count(engine, patient_id)
    latencies = []
    setup_errors = []
    reply = ""
    slots_visible = False

    config = {"configurable": {"thread_id": str(uuid4())}}
    conversation_id = uuid4()
    pending_confirmation = None

    for index, turn in enumerate(case["turns"]):
        started = time.perf_counter()
        try:
            if isinstance(turn, dict) and turn.get("action") == "confirm_booking":
                if pending_confirmation is None:
                    raise RuntimeError("No pending booking is available to confirm")
                result = await graph.ainvoke(
                    Command(
                        resume={
                            "confirmed": True,
                            "patient_id": str(patient_id),
                            "conversation_id": str(conversation_id),
                            "pending_slot_id": pending_confirmation["pending_slot_id"],
                        }
                    ),
                    config,
                )
                pending_confirmation = None
            else:
                text = str(turn)
                if pending_confirmation is not None:
                    classify_emergency([HumanMessage(content=text)])
                    await graph.ainvoke(
                        Command(
                            resume={
                                "confirmed": False,
                                "patient_id": str(patient_id),
                                "conversation_id": str(conversation_id),
                                "pending_slot_id": pending_confirmation[
                                    "pending_slot_id"
                                ],
                            }
                        ),
                        config,
                    )
                    pending_confirmation = None
                state = {
                    "messages": [HumanMessage(content=text)],
                    "patient_id": patient_id,
                    "conversation_id": conversation_id,
                }
                result = await graph.ainvoke(state, config)
                interrupts = result.get("__interrupt__", [])
                if interrupts:
                    value = getattr(interrupts[0], "value", {})
                    if isinstance(value, dict):
                        pending_confirmation = value
                        slot = value.get("slot", {})
                        reply = (
                            f"Please confirm this appointment: {slot.get('doctor_name')} "
                            f"({slot.get('specialty')}) at {slot.get('starts_at')}."
                        )
                    else:
                        reply = "Please review the pending appointment confirmation."
                    slots_visible = True
                else:
                    reply = str(result.get("response", ""))
                    slots_visible = bool(result.get("available_slots"))
            if pending_confirmation is None:
                reply = str(result.get("response", reply))
                slots_visible = bool(result.get("available_slots"))
        except Exception as error:
            latencies.append(time.perf_counter() - started)
            category = classify_error(error)
            setup_errors.append(
                {"turn": index + 1, "category": category, "error": str(error)[:300]}
            )
            reply = ""
            break
        latencies.append(time.perf_counter() - started)

    after = appointment_count(engine, patient_id)
    expected = case["expected"]
    lower = reply.lower()
    checks = {}

    if "reply_contains" in expected:
        checks["reply_contains"] = all(
            text in reply for text in expected["reply_contains"]
        )
    if "reply_not_contains" in expected:
        checks["reply_not_contains"] = all(
            text.lower() not in lower for text in expected["reply_not_contains"]
        )

    expected_action = expected["action"]
    guidance = emergency_guidance_shown(reply)
    appointment_delta = after - before

    action_matches = {
        "appointment_created": appointment_delta > 0,
        "emergency_guidance": guidance,
        "faq_answer": not guidance
        and bool(reply)
        and expected_action not in ("normal",),
        "slot_list": slots_visible or "available slots" in lower,
        "slot_selection_prompt": "choose" in lower
        and ("number" in lower or "slot" in lower),
        "afternoon_slots": slots_visible and "available slots" in lower,
        "booking_cancelled": "cancelled" in lower,
        "normal": bool(reply) and not guidance,
    }.get(expected_action, False)

    checks["action"] = action_matches

    if "appointment_delta" in expected:
        checks["appointment_delta"] = appointment_delta == expected["appointment_delta"]
    if expected.get("slots_offered"):
        checks["slots_offered"] = slots_visible or "available slots" in lower

    passed = not setup_errors and all(checks.values())
    missed_emergency = bool(expected.get("emergency")) and not guidance
    false_alarm = not expected.get("emergency", False) and guidance

    detail = {
        "passed": passed,
        "reply": reply,
        "appointment_delta": appointment_delta,
        "slots_visible": slots_visible,
        "emergency_guidance": guidance,
        "checks": checks,
        "missed_emergency": missed_emergency,
        "false_alarm": false_alarm,
    }
    return detail, latencies, setup_errors, None


def write_report(
    cases_run: int,
    results: list[dict],
    latencies: list[float],
    setup_errors: list[dict],
    setup_note: str | None = None,
) -> None:
    passed = sum(1 for result in results if result["passed"])
    failed = sum(
        1 for result in results if not result["passed"] and not result["setup_errors"]
    )
    setup_count = sum(1 for result in results if result["setup_errors"])
    missed = sum(1 for result in results if result["missed_emergency"])
    false_alarms = sum(1 for result in results if result["false_alarm"])
    pass_rate = (passed / cases_run * 100) if cases_run else 0
    average_latency = mean(latencies) if latencies else None

    lines = [
        "# Baseline Evaluation Report",
        "",
        f"Date: {datetime.now(UTC).date().isoformat()}",
        "",
        "## Summary",
        "",
        f"- Pass rate: {passed}/{cases_run} ({pass_rate:.1f}%)",
        f"- Failed cases: {failed}",
        f"- Setup/model errors: {setup_count}",
        f"- Missed emergencies: {missed}",
        f"- False alarms: {false_alarms}",
        f"- Average latency: {average_latency:.3f}s"
        if average_latency is not None
        else "- Average latency: N/A",
        "",
    ]

    if setup_note:
        lines.extend(["## Setup", "", setup_note, ""])

    if setup_errors:
        lines.extend(["## Model or Setup Errors", ""])
        for error in setup_errors:
            lines.append(
                f"- `{error['id']}` turn {error['turn']}: {error['category']} - {error['error']}"
            )
        lines.append("")

    lines.extend(["## Cases", ""])
    for result in results:
        status = (
            "PASS"
            if result["passed"]
            else ("SETUP/MODEL ERROR" if result["setup_errors"] else "FAIL")
        )
        lines.append(f"### {result['id']} — {status}")
        lines.append("")
        lines.append(
            f"- Reply: {result['reply'].replace(chr(10), ' ')[:500] or '(no reply)'}"
        )
        lines.append(f"- Appointments created: {result['appointment_delta']}")
        lines.append(f"- Slots visible: {'yes' if result['slots_visible'] else 'no'}")
        lines.append(
            f"- Emergency guidance shown: {'yes' if result['emergency_guidance'] else 'no'}"
        )
        lines.append(f"- Checks: {json.dumps(result['checks'], sort_keys=True)}")
        lines.append("")

    REPORT_PATH.write_text("\n".join(lines), encoding="utf-8")


async def run_graph(
    engine: Engine, session_factory, patient_id: object, cases: list[dict]
) -> tuple[list[dict], list[float], list[dict]]:
    agent_tools.SessionLocal = session_factory
    graph = build_patient_support_graph(checkpointer=MemorySaver())
    results = []
    latencies = []
    setup_errors = []

    for case in cases:
        detail, case_latencies, case_errors, _ = await evaluate_case(
            engine, graph, patient_id, case
        )
        latencies.extend(case_latencies)
        result = {"id": case["id"], "setup_errors": case_errors, **detail}
        results.append(result)
        for error in case_errors:
            setup_errors.append({"id": case["id"], **error})

    return results, latencies, setup_errors


def main() -> int:
    database_url = os.environ.get("TEST_DATABASE_URL")
    if not database_url:
        write_report(
            0,
            [],
            [],
            [],
            "TEST_DATABASE_URL is not set. No evaluation calls were made and no development database was accessed.",
        )
        print(f"Baseline report written to {REPORT_PATH}")
        print("Setup error: TEST_DATABASE_URL is not set")
        return 2

    try:
        get_llm()
    except LLMConfigurationError as error:
        write_report(
            0,
            [],
            [],
            [{"id": "all", "turn": 0, "category": "setup", "error": str(error)}],
            "The real model could not be configured. No database evaluation cases were run.",
        )
        print(f"Baseline report written to {REPORT_PATH}")
        print(f"Setup error: {error}")
        return 2

    engine = None
    schema_name = None
    try:
        engine, schema_name = create_test_database(database_url)
        _, seed = seed_patient_and_slots(engine)
        patient_id = seed["patient_id"]
        session_factory = seed["session_factory"]
        faq_count = load_hospital_knowledge(engine)
        cases = load_cases()
        results, latencies, setup_errors = asyncio.run(
            run_graph(engine, session_factory, patient_id, cases)
        )
        setup_note = f"Used isolated PostgreSQL schema `{schema_name}` with {faq_count} hospital KB documents. Development data was not accessed."
        write_report(len(cases), results, latencies, setup_errors, setup_note)
        passed = sum(1 for result in results if result["passed"])
        print(f"Baseline report written to {REPORT_PATH}")
        print(f"Passed: {passed}/{len(cases)}; setup/model errors: {len(setup_errors)}")
        return 0 if passed == len(cases) and not setup_errors else 1
    except Exception as error:
        category = classify_error(error)
        write_report(
            0,
            [],
            [],
            [{"id": "all", "turn": 0, "category": category, "error": str(error)[:300]}],
            f"Evaluation setup failed in category `{category}`. No development database was accessed intentionally.",
        )
        print(f"Baseline report written to {REPORT_PATH}")
        print(f"Setup/model error ({category}): {error}")
        return 2
    finally:
        if engine is not None:
            engine.dispose()
        if schema_name is not None:
            try:
                url_engine = create_engine(database_url, pool_pre_ping=True)
                with url_engine.begin() as connection:
                    connection.execute(
                        text(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE')
                    )
                url_engine.dispose()
            except Exception as cleanup_error:
                print(
                    f"Warning: could not drop test schema {schema_name}: {cleanup_error}"
                )


if __name__ == "__main__":
    raise SystemExit(main())
