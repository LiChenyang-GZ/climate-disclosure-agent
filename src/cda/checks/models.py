from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Pillar = Literal["governance", "strategy", "risk_management", "metrics_targets", "asic_review"]
DocumentKind = Literal["sustainability", "annual", "other"]
InconsistencyType = Literal["T1", "T2", "T3", "T4", "T5"]


def normalise_query(text: str) -> str:
    """Return a query with lowercase text and collapsed whitespace."""
    return re.sub(r"\s+", " ", text.strip().lower())


class FrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    @field_validator("*", mode="before")
    @classmethod
    def strip_strings(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        if isinstance(value, list):
            return [item.strip() if isinstance(item, str) else item for item in value]
        return value

    @field_validator("*", mode="after")
    @classmethod
    def reject_empty_strings(cls, value: object) -> object:
        if isinstance(value, str) and not value:
            raise ValueError("string must be non-empty")
        if isinstance(value, list) and any(isinstance(item, str) and not item for item in value):
            raise ValueError("strings must be non-empty")
        return value


class Source(FrozenModel):
    standard: str
    references: list[str] = Field(min_length=1)
    asic: str | None = None
    law: str | None = None


class Relief(FrozenModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    description: str


class FactSpec(FrozenModel):
    name: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    unit: str
    description: str


class Question(FrozenModel):
    """One independent D99 question. Omitted 'per' means one answer for the check."""

    key: str = Field(default="main", pattern=r"^[a-z][a-z0-9_]*$")
    text: str
    per: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]*$")
    condition: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]*$")
    reliefs: tuple[str, ...] = ()


class Element(FrozenModel):
    id: str = Field(pattern=r"^[GSRMA][0-9]\.[1-9]$")
    text: str
    required: bool
    precondition: str | None = None
    reliefs: list[str] = Field(default_factory=list)
    questions: tuple[Question, ...] | None = Field(
        default=None, min_length=1, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def validate_questions(self) -> Self:
        if self.questions is not None:
            if self.precondition or self.reliefs:
                raise ValueError("D99 conditions and reliefs belong to individual questions")
            if len({q.key for q in self.questions}) != len(self.questions):
                raise ValueError(f"Duplicate question key in {self.id}")
        return self


def element_status(answers: Iterable[tuple[bool, str]]) -> str:
    """D94 only. D99 submissions and labels use checks.assessment instead."""
    applicable = [answer for required, answer in answers if required and answer != "not_applicable"]
    if not applicable:
        return "not_applicable"
    met = sum(answer in {"present", "relief"} for answer in applicable)
    if met == len(applicable):
        return "evidence_found"
    return "partial_evidence" if met else "no_evidence_found"


class Check(FrozenModel):
    id: str = Field(pattern=r"^[GSRMA][0-9]$")
    title: str
    shape: Literal["present", "absent", "every"]
    terms: list[str] = Field(default_factory=list)
    precondition: str | None = None
    elements: list[Element] = Field(default_factory=list)
    pillar: Pillar
    source: Source
    requirement: str
    counts_as_evidence: list[str] = Field(min_length=1)
    does_not_count: list[str] = Field(min_length=1)
    allowed_reliefs: list[Relief]
    facts: list[FactSpec]
    preferred_documents: list[DocumentKind] = Field(min_length=1)
    queries: list[str] = Field(min_length=2, max_length=3)
    cross_document: bool
    inconsistency_types: list[InconsistencyType]
    min_searches: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def validate_shape(self) -> Self:
        if self.precondition is not None and self.shape != "every":
            raise ValueError("Only every checks may have a precondition")
        if self.shape == "absent" and (self.allowed_reliefs or self.facts):
            raise ValueError("Absent checks cannot have allowed_reliefs or facts")
        if self.shape == "present" and self.terms:
            raise ValueError("Present checks cannot have terms")
        if self.shape != "present" and len(self.terms) < 5:
            raise ValueError("Absent and every checks require at least five terms")
        if self.shape == "present":
            if not 3 <= len(self.elements) <= 6:
                raise ValueError("Present checks require 3-6 elements")
            if not any(e.required for e in self.elements):
                raise ValueError("At least one element must be required")
            for n, element in enumerate(self.elements, 1):
                if element.id != f"{self.id}.{n}":
                    raise ValueError(f"Expected element {self.id}.{n}")
        elif self.elements:
            raise ValueError("Only present checks can have elements")
        allowed = {r.id for r in self.allowed_reliefs}
        if any(e.questions for e in self.elements) and not all(e.questions for e in self.elements):
            raise ValueError("D99 requires a question list for every element of the check")
        used = {r for e in self.elements for r in e.reliefs}
        used.update(r for e in self.elements for q in e.questions or () for r in q.reliefs)
        if used != allowed:
            raise ValueError(
                f"Element reliefs {sorted(used)} must match allowed_reliefs {sorted(allowed)}"
            )
        return self

    def allows_status(self, status: str) -> bool:
        """Model submissions and review changes use the same shape rules."""
        if self.shape == "present":
            if status == "not_applicable":
                if self.elements[0].questions:
                    return all(
                        q.condition is not None or q.per is not None
                        for e in self.elements
                        if e.required
                        for q in e.questions or ()
                    )
                return any(e.required and e.precondition is not None for e in self.elements)
            return status in {
                "evidence_found",
                "partial_evidence",
                "no_evidence_found",
                "inconsistent",
            }
        if status == "not_applicable":
            return self.shape == "every" and self.precondition is not None
        return status in {"issue_found", "no_issue_found"}

    @field_validator("preferred_documents")
    @classmethod
    def preferred_documents_are_unique(cls, value: list[DocumentKind]) -> list[DocumentKind]:
        if len(value) != len(set(value)):
            raise ValueError("preferred_documents must not contain duplicates")
        return value

    @field_validator("queries")
    @classmethod
    def queries_are_unique(cls, value: list[str]) -> list[str]:
        normalised = [normalise_query(query) for query in value]
        if len(normalised) != len(set(normalised)):
            raise ValueError("queries must not contain duplicates after normalisation")
        return value


class Defaults(FrozenModel):
    min_searches: int = Field(ge=1)


class CheckSet(FrozenModel):
    version: str
    defaults: Defaults
    checks: list[Check]
    sha256: str

    def get(self, check_id: str) -> Check:
        for check in self.checks:
            if check.id == check_id:
                return check
        raise KeyError(f"Unknown check id: {check_id}")

    def ids(self) -> list[str]:
        return [check.id for check in self.checks]

    def scan_ids(self) -> list[str]:
        return [check.id for check in self.checks if check.shape in ("absent", "every")]

    def min_searches_for(self, check_id: str) -> int:
        check = self.get(check_id)
        return check.min_searches if check.min_searches is not None else self.defaults.min_searches
