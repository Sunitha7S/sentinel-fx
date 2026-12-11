"""What agents say. Reports inform people and the record; no code reads their prose."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from sentinel.domain.decision import RiskDecision, SignalCandidate

__all__ = ["AgentReport", "AgentStatus", "Confidence", "Critique", "Verdict"]


class AgentStatus(StrEnum):
    OK = "OK"
    CAUTION = "CAUTION"
    BLOCK = "BLOCK"
    FAILED = "FAILED"


class Confidence(StrEnum):
    NONE = "NONE"
    LOW = "LOW"
    MEDIUM = "MEDIUM"


@dataclass(frozen=True, slots=True)
class AgentReport:
    agent: str
    status: AgentStatus
    summary: str


@dataclass(frozen=True, slots=True)
class Critique:
    """The independent critic's opinion of one candidate. It can veto, never approve alone."""

    passed: bool
    confidence: Confidence
    objections: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Verdict:
    """The combined answer for one candidate."""

    candidate: SignalCandidate
    decision: RiskDecision
    approved: bool
    confidence: Confidence
    reasons: tuple[str, ...]
    explanation: str
