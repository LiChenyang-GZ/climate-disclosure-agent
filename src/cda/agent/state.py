"""Per-check state; never shared across workers."""

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

from cda.agent.finding import FactArgs, SubmitFinding, SubmitQuestions
from cda.db.enums import ElementAnswerValue
from cda.llm.types import Message, ToolCall
from cda.tools.context import ToolContext
from cda.tools.envelope import ToolResult
from cda.verify.evidence import EvidenceCheck


@dataclass
class ElementResult:
    id: str
    required: bool
    answer: ElementAnswerValue
    relief_id: str | None
    note: str | None
    evidence: list[EvidenceCheck]
    question_key: str = "main"
    object_id: str = "single"
    rejected_evidence: list[EvidenceCheck] = field(default_factory=list)


@dataclass
class WorkerResult:
    check_id: str
    status: str
    confidence: Literal["high", "low"] | None
    rationale: str
    missing_aspects: list[str]
    relief_applied: bool
    needs_review_reason: str | None
    evidence: list[EvidenceCheck]
    facts: list[FactArgs]
    steps: int
    tokens_in: int
    tokens_out: int
    cost_usd: Decimal
    # D88: the model's own status when code overrides it.
    proposed_status: str | None = None
    elements: list[ElementResult] = field(default_factory=list)
    review_reasons: list[str] = field(default_factory=list)
    raw_answers: dict[str, Any] | None = None


@dataclass
class WorkerState:
    context: ToolContext
    history: list[Message] = field(default_factory=list)
    messages: list[Message] = field(default_factory=list)
    parts: dict[str, str] = field(default_factory=dict)
    candidate_units: list[str] = field(default_factory=list)
    step: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cost: Decimal = Decimal(0)
    forced: bool = False
    invalid: int = 0
    verification_failures: int = 0
    call: ToolCall | None = None
    tool_result: ToolResult | None = None
    submission: SubmitFinding | None = None
    questions: SubmitQuestions | None = None
    truncated: bool = False
    # Why the last output was rejected; stored as the rationale of an error finding.
    error_detail: str | None = None
    evidence: list[EvidenceCheck] = field(default_factory=list)
    result: WorkerResult | None = None
    route: str = "build_prompt"
