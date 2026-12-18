from __future__ import annotations

import pytest
from pydantic import ValidationError

from cda.checks.loader import load_check_set
from cda.checks.models import Check, normalise_query


def test_models_are_frozen() -> None:
    check = load_check_set().get("G1")

    with pytest.raises(ValidationError):
        check.title = "Changed title"  # type: ignore[misc]


def test_normalise_query() -> None:
    assert normalise_query("  Scenario   ANALYSIS ") == "scenario analysis"


def test_check_rejects_invalid_values() -> None:
    payload = load_check_set().get("G1").model_dump()
    payload["requirement"] = "   "

    with pytest.raises(ValidationError, match="requirement"):
        Check.model_validate(payload)


def test_element_catalogue():
    checks = load_check_set()
    assert checks.version == "2026.12.3"
    present = [c for c in checks.checks if c.shape == "present"]
    assert len(present) == 12
    for c in present:
        assert 3 <= len(c.elements) <= 6
        assert [e.id for e in c.elements] == [f"{c.id}.{n + 1}" for n in range(len(c.elements))]
    assert all(not checks.get(cid).elements for cid in ("A1", "A2", "A3"))
    elements = [e for c in present for e in c.elements]
    assert len(elements) == 60
    assert [e.id for e in elements if not e.required] == ["A4.2", "A4.3"]


def test_element_conditions_and_reliefs():
    elements = [e for c in load_check_set().checks for e in c.elements]
    assert [e.id for e in elements if e.precondition] == ["S4.5", "M3.5", "M3.6"]
    financial = ["not_separately_identifiable", "lacks_skills_capabilities_resources"]
    assert {e.id: e.reliefs for e in elements if e.reliefs} == {
        "S3.6": ["no_prior_period_progress"],
        "S4.1": financial[:1],
        "S4.3": financial,
        "S4.4": financial,
        "S5.3": ["qualitative_scenario_analysis"],
        "M1.3": ["scope3_first_year"],
        "M1.4": ["nger_measurement"],
        **{f"M3.{n}": ["no_targets_set"] for n in range(1, 5)},
    }


@pytest.mark.parametrize(
    "case",
    [
        "prefix",
        "gap",
        "seven",
        "two",
        "absent",
        "every",
        "unknown relief",
        "unused relief",
        "optional only",
    ],
)
def test_invalid_elements(case):
    checks = load_check_set()
    data = checks.get("M1").model_dump()
    items = data["elements"]
    match case:
        case "prefix":
            items[0]["id"] = "M2.1"
        case "gap":
            items[-1]["id"] = "M1.6"
        case "seven":
            items.extend([dict(items[0], id=f"M1.{i}") for i in (6, 7)])
        case "two":
            del items[2:]
            data["allowed_reliefs"] = []
        case "absent" | "every":
            data = checks.get("A1" if case == "absent" else "A2").model_dump()
            data["elements"] = [dict(items[0], id=data["id"] + ".1")]
        case "unknown relief":
            items[0]["reliefs"] = ["no_targets_set"]
        case "unused relief":
            items[2]["reliefs"] = []
        case "optional only":
            for item in items:
                item["required"] = False
    with pytest.raises(ValidationError):
        Check.model_validate(data)
