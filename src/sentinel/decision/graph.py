"""The decision graph: agents in a fixed order, failing closed at every step.

No language model chooses an edge. Any exception in any node routes straight to
``failed_closed``, whose verdicts are all BLOCKED; a node after it never runs. If even that
fails, ``run_graph`` returns no verdicts, which callers treat as no trade.
"""

from __future__ import annotations

import operator
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Annotated, Any, Final, TypedDict

from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context

from sentinel.decision.fail_closed import blocked
from sentinel.domain.agents import AgentReport, AgentStatus, Confidence, Critique, Verdict
from sentinel.domain.decision import RiskDecision, SignalCandidate
from sentinel.domain.types import CandidateId, DecisionId

__all__ = ["NODE_ORDER", "CycleState", "Node", "run_graph"]

NODE_ORDER: Final = (
    "perceive",
    "generate",
    "critique",
    "risk",
    "portfolio",
    "select",
)


class CycleState(TypedDict, total=False):
    as_of: datetime
    reports: Annotated[list[AgentReport], operator.add]
    errors: Annotated[list[str], operator.add]
    candidates: tuple[SignalCandidate, ...]
    critiques: Mapping[CandidateId, Critique]
    decisions: Mapping[CandidateId, RiskDecision]
    objections: Mapping[CandidateId, tuple[str, ...]]
    verdicts: tuple[Verdict, ...]


type Node = Callable[[CycleState], CycleState]


def _guarded(name: str, node: Node) -> Node:
    def run(state: CycleState) -> CycleState:
        try:
            return node(state)
        except Exception as exc:  # noqa: BLE001 - deliberately total
            problem = f"{name}: {type(exc).__name__}: {str(exc)[:300]}"
            report = AgentReport(name, AgentStatus.FAILED, problem)
            return {"errors": [problem], "reports": [report]}

    return run


def _failed_closed(state: CycleState) -> CycleState:
    reason = "fail-closed: " + "; ".join(state.get("errors", []))
    verdicts = tuple(
        Verdict(
            candidate=c,
            decision=blocked(
                decision_id=DecisionId(f"dec:{c.candidate_id}"),
                candidate_id=c.candidate_id,
                as_of=state["as_of"],
                reason=reason,
            ),
            approved=False,
            confidence=Confidence.NONE,
            reasons=(reason,),
            explanation=f"TRADE BLOCKED: {reason}",
        )
        for c in state.get("candidates", ())
    )
    return {"verdicts": verdicts}


def _compile(nodes: Mapping[str, Node], order: Sequence[str]) -> Any:
    graph: Any = StateGraph(CycleState)
    for name in order:
        graph.add_node(name, _guarded(name, nodes[name]))
    graph.add_node("failed_closed", _failed_closed)
    graph.add_edge(START, order[0])
    for name, following in zip(order, [*order[1:], END], strict=True):
        graph.add_conditional_edges(
            name,
            lambda s: "failed" if s.get("errors") else "ok",
            {"failed": "failed_closed", "ok": following},
        )
    graph.add_edge("failed_closed", END)
    return graph.compile()


def run_graph(nodes: Mapping[str, Node], as_of: datetime) -> CycleState:
    try:
        start: CycleState = {"as_of": as_of, "reports": [], "errors": []}
        # The library can upload traces if an environment variable asks it to. Never here.
        with tracing_context(enabled=False):
            result: CycleState = _compile(nodes, NODE_ORDER).invoke(start)
        return result
    except Exception as exc:  # noqa: BLE001 - the orchestrator itself must fail closed too
        problem = f"orchestrator: {type(exc).__name__}: {str(exc)[:300]}"
        return {
            "as_of": as_of,
            "errors": [problem],
            "reports": [AgentReport("orchestrator", AgentStatus.FAILED, problem)],
            "candidates": (),
            "verdicts": (),
        }
