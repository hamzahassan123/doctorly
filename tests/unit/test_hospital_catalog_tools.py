"""Agent tools over the loaded catalogs, and the retrieval ranking logic."""

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from doctorly.agents import tools as agent_tools
from doctorly.ingest.slots import sync_slots
from doctorly.ingest.structured import load_structured, upsert_structured
from doctorly.models import Base
from doctorly.services.retrieval import (
    RankedChunk,
    RetrievalService,
    keyword_query,
    reciprocal_rank_fusion,
)

DATA_DIR = Path(__file__).resolve().parents[2] / "data"


@pytest.fixture
def catalog_session(monkeypatch) -> Iterator[sessionmaker]:
    engine = create_engine(
        "sqlite+pysqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        upsert_structured(session, load_structured(DATA_DIR / "structured"))
        sync_slots(
            session,
            weeks=2,
            timezone=ZoneInfo("Asia/Karachi"),
            now=datetime.now(UTC),
        )
        session.commit()
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(agent_tools, "SessionLocal", factory)
    yield factory
    engine.dispose()


# --- Lab and radiology lookups -------------------------------------------


def test_find_lab_test_by_lay_term_returns_price_and_fasting(catalog_session) -> None:
    result = agent_tools.find_lab_test.func(query="sugar test")

    assert result["ok"] is True
    [test] = result["tests"]
    assert test["code"] == "LAB-FBS"
    assert test["price_pkr"] == 400
    assert test["fasting_hours"] == 8
    assert "Rawalpindi Hospital" in test["available_at"]


def test_find_lab_test_tolerates_typos_and_asks_when_several_match(catalog_session) -> None:
    lipid = agent_tools.find_lab_test.func(query="lipd profle")
    thyroid = agent_tools.find_lab_test.func(query="thyroid")

    assert lipid["tests"][0]["code"] == "LAB-LIPID"
    assert {t["code"] for t in thyroid["tests"]} >= {"LAB-TSH", "LAB-TFT"}
    assert "ask before quoting a price" in thyroid["instruction"]


def test_unknown_test_returns_nothing_and_says_not_to_guess(catalog_session) -> None:
    result = agent_tools.find_lab_test.func(query="unicorn blood panel")

    assert result["tests"] == []
    assert "Do not guess" in result["instruction"]


def test_find_radiology_service_reports_branch_availability(catalog_session) -> None:
    result = agent_tools.find_radiology_service.func(query="MRI knee", branch="Rawalpindi")

    [service] = result["services"]
    assert service["code"] == "RAD-MRI-KNEE"
    assert service["available_at"] == ["G-10 Main Hospital"]
    assert service["available_at_requested_branch"] is False


def test_ambiguous_branch_name_asks_which_one(catalog_session) -> None:
    result = agent_tools.find_radiology_service.func(query="MRI brain", branch="Islamabad")

    assert result["ok"] is False
    assert result["error"]["code"] == "branch_ambiguous"
    assert {b["key"] for b in result["branches"]} == {"isb-g10", "isb-e11"}


def test_list_branches(catalog_session) -> None:
    result = agent_tools.list_branches.func()

    keys = [branch["key"] for branch in result["branches"]]
    assert keys[0] == "isb-g10"  # main hospital first
    assert set(keys) == {"isb-g10", "isb-e11", "rwp-saddar"}
    e11 = next(b for b in result["branches"] if b["key"] == "isb-e11")
    assert e11["emergency_24h"] is False


# --- Doctors and slots with branch filters -------------------------------


def test_find_doctors_filters_by_gender_and_branch(catalog_session) -> None:
    result = agent_tools.find_doctors.func(
        specialty="Gynecology", gender="female", branch="rwp-saddar"
    )

    [doctor] = result["doctors"]
    assert doctor["display_name"] == "Dr. Rabia Anwar"
    assert doctor["fee_pkr"] == 3000
    assert doctor["branches"] == ["Rawalpindi Hospital"]
    assert "FCPS (Gynecology and Obstetrics)" in doctor["qualifications"]


def test_find_slots_at_a_branch_names_the_branch(catalog_session) -> None:
    result = agent_tools.find_slots.func(
        specialty_request=None, specialty="Cardiology", branch="rwp-saddar"
    )

    assert result["ok"] is True
    assert result["slots"], "Dr. Kamran Javed has Rawalpindi slots every week"
    assert {slot["branch"] for slot in result["slots"]} == {"Rawalpindi Hospital"}
    assert {slot["doctor_name"] for slot in result["slots"]} == {"Dr. Kamran Javed"}


def test_unknown_branch_is_an_error_not_an_empty_result(catalog_session) -> None:
    result = agent_tools.find_slots.func(
        specialty_request=None, specialty="Cardiology", branch="Lahore"
    )

    assert result["ok"] is False
    assert result["error"]["code"] == "branch_unknown"


# --- Retrieval ranking ---------------------------------------------------


def test_reciprocal_rank_fusion_rewards_agreement() -> None:
    scores = reciprocal_rank_fusion([["a", "b", "c"], ["b", "d"]], k=60)

    assert max(scores, key=scores.get) == "b"
    assert scores["b"] == pytest.approx(1 / 62 + 1 / 61)
    assert scores["d"] == pytest.approx(1 / 62)


def test_keyword_query_cannot_inject_tsquery_operators() -> None:
    assert keyword_query("HbA1c & fasting | !(drop)") == "hba1c | fasting | drop"
    assert keyword_query("Beacon ?") is None


def test_search_faq_threshold_allows_more_distance_for_keyword_hits() -> None:
    def ranked(name: str, distance: float, keyword_rank: int | None) -> RankedChunk:
        return RankedChunk(
            chunk=SimpleNamespace(title=name),
            score=0.0,
            vector_rank=1,
            keyword_rank=keyword_rank,
            distance=distance,
        )

    service = RetrievalService(session=None, embedding_service=object())
    service.search_hybrid = lambda *args, **kwargs: [
        ranked("close", 0.40, None),
        ranked("keyword-backed", 0.70, 3),
        ranked("far, no keyword", 0.70, None),
        ranked("far, keyword", 0.90, 1),
    ]

    kept = service.search_faq("question", max_distance=0.55, keyword_distance_margin=0.25)

    assert [chunk.title for chunk in kept] == ["close", "keyword-backed"]
