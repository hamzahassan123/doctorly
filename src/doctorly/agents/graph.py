from collections.abc import Callable

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from sqlalchemy.orm import Session

from doctorly.agents.nodes import (
    StructuredRouter,
    clarifying_node,
    emergency_node,
    make_booking_node,
    make_faq_node,
    make_router_node,
    route_from_decision,
)
from doctorly.agents.safety import classify_emergency
from doctorly.agents.state import AgentState
from doctorly.db.session import SessionLocal
from doctorly.services.retrieval import RetrievalService

SessionFactory = Callable[[], Session]


def _safety_gate(
    state: AgentState, emergency_classifier: object | None
) -> dict[str, object]:
    category, failed = classify_emergency(
        list(state["messages"]), classifier=emergency_classifier
    )
    return {"emergency_category": category, "safety_caution": failed}


def _route_after_safety(state: AgentState) -> str:
    if state.get("emergency_category"):
        return "emergency"
    return "booking" if state.get("booking_active") else "router"


def build_patient_support_graph(
    *,
    session_factory: SessionFactory = SessionLocal,
    router_model: StructuredRouter | None = None,
    emergency_classifier: object | None = None,
    retrieval_factory: Callable[[Session], RetrievalService] = RetrievalService,
    checkpointer: BaseCheckpointSaver | None = None,
):
    builder = StateGraph(AgentState)
    builder.add_node(
        "safety_gate",
        lambda state: _safety_gate(state, emergency_classifier),
    )
    builder.add_node("emergency_node", emergency_node)
    builder.add_node("router_node", make_router_node(router_model))
    builder.add_node("faq_node", make_faq_node(session_factory, retrieval_factory))
    builder.add_node("booking_node", make_booking_node(session_factory))
    builder.add_node("clarifying_node", clarifying_node)
    builder.add_edge(START, "safety_gate")
    builder.add_conditional_edges(
        "safety_gate",
        _route_after_safety,
        {
            "emergency": "emergency_node",
            "router": "router_node",
            "booking": "booking_node",
        },
    )
    builder.add_conditional_edges(
        "router_node",
        route_from_decision,
        {
            "faq": "faq_node",
            "booking": "booking_node",
            "emergency": "emergency_node",
            "clarifying": "clarifying_node",
        },
    )
    for node_name in (
        "emergency_node",
        "faq_node",
        "booking_node",
        "clarifying_node",
    ):
        builder.add_edge(node_name, END)
    return builder.compile(checkpointer=checkpointer)


patient_support_graph = build_patient_support_graph()
