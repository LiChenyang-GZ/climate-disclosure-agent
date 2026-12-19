"""D99: deterministic assessment of independently verified questions.

This is a post-verification boundary, not a model tool schema. Evidence identifiers
refer to verified passages. The caller establishes conditions, roster coverage
and search sufficiency. None of those decisions are taken from a model's status.
"""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from cda.checks.models import Check, Question
from cda.db.enums import ELEMENT_ANSWERS, ElementAnswerValue, FindingStatus


@dataclass(frozen=True)
class Key:
    element_id: str
    question: str = "main"
    object_id: str = "single"

    def __str__(self) -> str:
        return f"{self.element_id}/{self.question}/{self.object_id}"


@dataclass(frozen=True)
class Answer:
    key: Key
    answer: ElementAnswerValue
    evidence: tuple[str, ...] = ()
    reason: str | None = None
    relief_id: str | None = None


@dataclass(frozen=True)
class Inventory:
    """Known objects, not raw scan hits. An empty set needs an explicit basis."""

    objects: tuple[str, ...]
    complete: bool = False
    none_basis: str | None = None


@dataclass(frozen=True)
class Assessment:
    status: FindingStatus
    answers: dict[Key, Answer]
    missing: tuple[Key, ...]
    review_reasons: tuple[str, ...]

    @property
    def needs_review(self) -> bool:
        return bool(self.review_reasons)


def decide_status(
    check: Check,
    required: Iterable[ElementAnswerValue] = (),
    *,
    issue: bool = False,
    t3_discrepancy: bool = False,
    review: bool = False,
    triggered: bool | None = None,
) -> FindingStatus:
    """D99 precedence for completed checks. Execution errors stay with the runner."""
    if triggered is not None and not check.precondition:
        raise ValueError(f"{check.id} has no precondition")
    if check.shape != "present":
        if issue:
            return "issue_found"
        if review or (check.precondition and triggered is None):
            return "needs_review"
        if triggered is False:
            return "not_applicable"
        return "no_issue_found"

    if t3_discrepancy:
        return "inconsistent"
    values = set(required)
    if review or not values or "unclear" in values or not values.issubset(ELEMENT_ANSWERS):
        return "needs_review"
    values.discard("not_applicable")
    if not values:
        return "not_applicable"
    if "absent" in values:
        return "partial_evidence" if values & {"present", "relief"} else "no_evidence_found"
    return "evidence_found"


def _resolve(
    key: Key,
    question: Question,
    rows: list[Answer],
    condition: tuple[bool, str] | None,
    relief_bases: Mapping[tuple[Key, str], str],
    search_complete: bool,
) -> Answer:
    def uncertain(reason: str) -> Answer:
        refs = tuple(sorted({ref for row in rows for ref in row.evidence if ref.strip()}))
        return Answer(key, "unclear", refs, reason)

    if len(rows) > 1:
        return uncertain("duplicate_answer")
    if question.condition:
        if condition is None or not isinstance(condition[0], bool) or not condition[1].strip():
            return uncertain("unknown_condition")
        if not condition[0]:
            if rows and rows[0].answer != "not_applicable":
                return uncertain("conflicting_condition")
            return Answer(key, "not_applicable", (condition[1],))
    if not rows:
        return uncertain("missing_answer")
    row = rows[0]
    if row.answer not in ELEMENT_ANSWERS:
        return uncertain("invalid_answer")
    if row.answer == "not_applicable":
        return uncertain("unsupported_skip")
    if row.answer == "relief":
        if not row.relief_id or row.relief_id not in question.reliefs:
            return uncertain("unsupported_relief")
        basis = relief_bases.get((key, row.relief_id))
        if not basis or not basis.strip() or basis not in row.evidence:
            return uncertain("unverified_relief")
    elif row.relief_id is not None:
        return uncertain("unexpected_relief")
    if row.answer in ("present", "relief") and not any(ref.strip() for ref in row.evidence):
        return uncertain("missing_evidence")
    if row.answer == "absent" and not search_complete:
        return uncertain("insufficient_search")
    if row.answer == "unclear" and not row.reason:
        return uncertain("unspecified")
    return row


def assess(
    check: Check,
    submitted: Iterable[Answer],
    *,
    search_complete: bool,
    inventories: Mapping[str, Inventory] | None = None,
    conditions: Mapping[tuple[str, str], tuple[bool, str]] | None = None,
    relief_bases: Mapping[tuple[Key, str], str] | None = None,
    review_reasons: Iterable[str] = (),
    t3_discrepancy: bool = False,
) -> Assessment:
    """Expand the required keys before counting answers, including omitted objects.

    Conditions are keyed by (condition name, object ID) and contain a verified
    truth value and source. Relief eligibility (including period and scope)
    must be verified separately for this key and linked to its cited source.
    Only comparable, unexplained T3 differences take precedence over review.
    T2, T4, T6 and unresolved post-scan concerns go in review_reasons.
    """
    if not check.elements or not all(e.questions for e in check.elements):
        raise ValueError("Expected a D99 positive check")
    inventories = inventories or {}
    conditions = conditions or {}
    relief_bases = relief_bases or {}
    issues = set(review_reasons)
    rules = {(e.id, q.key): q for e in check.elements for q in e.questions or ()}
    required = {e.id for e in check.elements if e.required}
    optional = {e.id for e in check.elements if not e.required}
    groups = {q.per for q in rules.values() if q.per}
    objects = {g: set(inventories.get(g, Inventory(())).objects) for g in groups}
    by_key: dict[Key, list[Answer]] = defaultdict(list)
    for row in submitted:
        k = row.key
        spec = rules.get((k.element_id, k.question))
        if spec is None:
            if k.element_id not in optional:
                issues.add(f"unknown_question:{k}")
            continue
        # "*" only represents a group without known objects. Always regenerate
        # these derived rows from the independent inventory on reassessment.
        if spec.per and k.object_id == "*" and row.answer in ("unclear", "not_applicable"):
            continue
        if (
            not k.object_id.strip()
            or k.object_id == "*"
            or (spec.per is None) != (k.object_id == "single")
        ):
            if k.element_id in required:
                issues.add(f"invalid_object:{k}")
            continue
        if spec.per:
            objects[spec.per].add(k.object_id)
        by_key[k].append(row)

    answers: dict[Key, Answer] = {}
    for (element_id, name), question in rules.items():
        ids = ["single"]
        if question.per:
            group = question.per
            inventory = inventories.get(group, Inventory(()))
            ids = sorted(
                obj for obj in objects[group] if obj.strip() and obj not in ("single", "*")
            )
            if not ids:
                key = Key(element_id, name, "*")
                if (
                    not inventory.objects
                    and inventory.complete
                    and inventory.none_basis
                    and inventory.none_basis.strip()
                ):
                    answers[key] = Answer(key, "not_applicable", (inventory.none_basis,))
                else:
                    answers[key] = Answer(key, "unclear", reason="unresolved_inventory")
                continue
            if element_id in required and (
                not inventory.complete or inventory.none_basis or ids != sorted(inventory.objects)
            ):
                issues.add(f"unresolved_inventory:{group}")
        for object_id in ids:
            key = Key(element_id, name, object_id)
            condition = (
                conditions.get((question.condition, object_id)) if question.condition else None
            )
            answers[key] = _resolve(
                key, question, by_key[key], condition, relief_bases, search_complete
            )

    relevant = [a for k, a in answers.items() if k.element_id in required]
    issues.update(f"{a.reason}:{a.key}" for a in relevant if a.answer == "unclear")
    return Assessment(
        status=decide_status(
            check, (a.answer for a in relevant), review=bool(issues), t3_discrepancy=t3_discrepancy
        ),
        answers=answers,
        missing=tuple(a.key for a in relevant if a.answer == "absent"),
        review_reasons=tuple(sorted(issues)),
    )
