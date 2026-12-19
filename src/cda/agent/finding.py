"""Strict submission schema and check-specific rules."""

from collections.abc import Iterator
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from cda.checks.assessment import Answer, Inventory, Key
from cda.checks.models import Check, Element
from cda.db.enums import ElementAnswerValue, ProposedStatus
from cda.llm.types import ToolSpec
from cda.verify.evidence import EvidenceCheck, EvidenceItem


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


class Citation(Args):
    id: int = Field(strict=True)
    unit_id: str
    quote: str
    role: Literal["supports", "side_a", "side_b"]


class QuestionAnswer(Args):
    id: str
    question: str
    answer: ElementAnswerValue
    refs: list[int]
    relief_id: str | None
    note: str | None = Field(max_length=500)


class ObjectAnswers(Args):
    object_id: str
    answers: list[QuestionAnswer]


class SubmitQuestions(Args):
    """D99. Validate links per question, independently of the proposed status."""

    status: ProposedStatus
    rationale: str = Field(min_length=1, max_length=2000)
    objects: list[ObjectAnswers]
    evidence: list[Citation]
    facts: list[FactArgs] = Field(max_length=20)

    @field_validator("evidence", mode="before")
    @classmethod
    def unique_citations(cls, value: object) -> object:
        # A malformed entry still makes its id ambiguous if another entry uses it.
        if not isinstance(value, list):
            return value
        by_id: dict[int, Citation | None] = {}
        for item in value:
            ref = item.get("id") if isinstance(item, dict) else getattr(item, "id", None)
            if type(ref) is not int:
                continue
            try:
                by_id[ref] = None if ref in by_id else Citation.model_validate(item)
            except ValidationError:
                by_id[ref] = None
        return [citation for citation in by_id.values() if citation is not None]

    def citations(self) -> dict[str, EvidenceItem]:
        items = {}
        for e in self.evidence:
            if not e.quote.strip():
                continue
            try:
                uid = UUID(e.unit_id)
            except ValueError:
                continue
            items[str(e.id)] = EvidenceItem(uid, e.quote, e.role)
        return items

    def inventories(
        self,
        check: Check,
        known: dict[str, Inventory] | None,
        verified: dict[str, EvidenceCheck],
    ) -> dict[str, Inventory]:
        """Keep named objects even when no answer is submitted for them.

        A model can add a lead but cannot certify completeness or an empty roster.
        Infer group membership only where there is one possible dynamic group.
        """
        result = dict(known or {})
        for group, inv in result.items():
            if inv.none_basis:
                ref = f"inventory:{group}"
                result[group] = (
                    Inventory((), True, ref) if ref in verified else Inventory(inv.objects)
                )
        groups = {q.per for e in check.elements for q in e.questions or () if q.per}
        if len(groups) == 1:
            group = next(iter(groups))
            inventory = result.get(group, Inventory(()))
            named = {
                o.object_id
                for o in self.objects
                if o.object_id.strip() and o.object_id not in ("*", "single")
            }
            if named.difference(inventory.objects):
                result[group] = Inventory(tuple(sorted(named.union(inventory.objects))))
        return result

    def keyed_answers(self) -> Iterator[tuple[Key, QuestionAnswer]]:
        for group in self.objects:
            for a in group.answers:
                yield Key(a.id, a.question, group.object_id), a

    def answers(self, verified: dict[str, EvidenceCheck]) -> list[Answer]:
        rows = []
        for key, a in self.keyed_answers():
            requested = {str(ref) for ref in a.refs}
            refs = tuple(sorted(requested.intersection(verified)))
            if len(a.refs) > 5 or len(refs) != len(requested):
                reason = "citation_limit" if len(a.refs) > 5 else "quote_verification_failed"
                rows.append(Answer(key, "unclear", refs, reason))
            else:
                rows.append(Answer(key, a.answer, refs, a.note, a.relief_id))
        return rows


def submission_tool(check: Check) -> ToolSpec:
    schema = SubmitQuestions if check.elements and check.elements[0].questions else SubmitFinding
    return ToolSpec("submit_finding", "Submit the finding for this check.", schema)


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
