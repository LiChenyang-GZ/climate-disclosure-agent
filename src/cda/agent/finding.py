"""Strict submission schema and check-specific rules."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from cda.checks.models import Check, Element
from cda.db.enums import ElementAnswerValue, ProposedStatus
from cda.verify.evidence import EvidenceItem


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ElementEvidenceArgs(Args):
    unit_id: str
    quote: str = Field(min_length=1)

    @field_validator("unit_id")
    @classmethod
    def uuid_string(cls, value: str) -> str:
        UUID(value)
        return value


class EvidenceArgs(ElementEvidenceArgs):
    role: Literal["supports", "side_a", "side_b"]


class ElementAnswer(Args):
    id: str
    answer: ElementAnswerValue
    evidence: list[ElementEvidenceArgs] = Field(max_length=5)
    relief_id: str | None
    note: str | None = Field(max_length=500)

    def check_rules(self, element: Element) -> None:
        if self.answer == "relief":
            if self.relief_id not in element.reliefs:
                raise ValueError(f"{self.id}: relief not allowed")
        elif self.relief_id is not None:
            raise ValueError(f"{self.id}: relief_id only allowed for relief")
        if self.answer == "not_applicable" and not (
            element.precondition and self.note and self.note.strip()
        ):
            raise ValueError(f"{self.id}: not_applicable requires a precondition and note")
        if self.answer in {"present", "relief"}:
            if not self.evidence:
                raise ValueError(f"{self.id}: evidence required")
        elif self.evidence:
            raise ValueError(f"{self.id}: evidence forbidden for {self.answer}")


class FactArgs(Args):
    name: str
    value: float | None = Field(allow_inf_nan=False)
    unit: str | None
    scope: str | None
    year: int | None
    unit_id: str
    raw: str

    @field_validator("unit_id")
    @classmethod
    def uuid_string(cls, value: str) -> str:
        UUID(value)
        return value


class SubmitFinding(Args):
    status: ProposedStatus
    rationale: str = Field(min_length=1, max_length=2000)
    missing_aspects: list[str]
    elements: list[ElementAnswer] = Field(max_length=6)
    evidence: list[EvidenceArgs] = Field(max_length=10)
    facts: list[FactArgs] = Field(max_length=20)

    def evidence_items(self) -> list[EvidenceItem]:
        """Verifier order is finding first, then each answer in submission order."""
        return [EvidenceItem(UUID(e.unit_id), e.quote, e.role) for e in self.evidence] + [
            EvidenceItem(UUID(e.unit_id), e.quote, "supports")
            for element in self.elements
            for e in element.evidence
        ]

    def drop_uncited_facts(self) -> int:
        """Drop facts whose unit is not in the evidence list; return how many were dropped.

        Uncited facts made check_rules reject the whole finding (most invalid_output
        errors in the 27 Oct dev-set runs). No-evidence findings keep their own rule.
        """
        if not self.facts or self.status in {"no_evidence_found", "not_applicable"}:
            return 0
        ids = {e.unit_id for e in self.evidence_items()}
        if not ids:
            return 0
        kept = [f for f in self.facts if UUID(f.unit_id) in ids]
        dropped = len(self.facts) - len(kept)
        self.facts = kept
        return dropped

    def check_rules(self, check: Check) -> None:
        if not check.allows_status(self.status):
            raise ValueError(f"{self.status} is not allowed for {check.id} ({check.shape})")
        expected = {e.id: e for e in check.elements}
        if len(self.elements) != len(expected) or {a.id for a in self.elements} != expected.keys():
            raise ValueError(f"Answer each element of {check.id} exactly once: {list(expected)}")
        for answer in self.elements:
            answer.check_rules(expected[answer.id])
        ids = {e.unit_id for e in self.evidence_items()}
        if self.status in {"evidence_found", "partial_evidence", "issue_found"} and not ids:
            raise ValueError("Evidence required")
        if self.status in {"no_evidence_found", "not_applicable"} and (self.evidence or self.facts):
            raise ValueError("No evidence status forbids evidence and facts")
        if self.status == "inconsistent" and not {"side_a", "side_b"} <= {
            e.role for e in self.evidence
        }:
            raise ValueError("Both sides required")
        if self.status == "issue_found" and not any(item.strip() for item in self.missing_aspects):
            raise ValueError("Name the issue in missing_aspects")
        for fact in self.facts:
            if fact.name not in {f.name for f in check.facts}:
                raise ValueError("Fact name not allowed")
            if UUID(fact.unit_id) not in ids:
                raise ValueError("Fact must cite evidence")
