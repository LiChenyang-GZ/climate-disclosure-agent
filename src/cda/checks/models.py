from __future__ import annotations

import re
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


class Check(FrozenModel):
    id: str = Field(pattern=r"^[GSRMA][0-9]$")
    title: str
    shape: Literal["present", "absent", "every"]
    terms: list[str] = Field(default_factory=list)
    precondition: str | None = None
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
        return self

    def allows_status(self, status: str) -> bool:
        """Model submissions and review changes use the same shape rules."""
        if self.shape == "present":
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
