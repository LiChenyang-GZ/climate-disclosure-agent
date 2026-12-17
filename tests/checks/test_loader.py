from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from cda.checks.loader import REQUIRED_CHECK_IDS, CheckSetError, load_check_set

CHECKS_PATH = Path(__file__).parents[2] / "src" / "cda" / "checks" / "checks.yaml"


@pytest.fixture
def yaml_data() -> dict[str, Any]:
    return yaml.safe_load(CHECKS_PATH.read_bytes())


def write_data(tmp_path: Path, data: dict[str, Any]) -> Path:
    path = tmp_path / "checks.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def test_packaged_check_set_loads_with_raw_file_hash() -> None:
    check_set = load_check_set()

    assert len(check_set.checks) == 15
    assert check_set.ids() == list(REQUIRED_CHECK_IDS)
    assert check_set.version == "2026.12.2"
    assert len(check_set.sha256) == 64
    assert check_set.sha256 == hashlib.sha256(CHECKS_PATH.read_bytes()).hexdigest()


def test_min_searches_override_and_default() -> None:
    check_set = load_check_set()

    assert check_set.min_searches_for("S5") == 6
    assert check_set.min_searches_for("G1") == 4


def test_get_returns_checks_and_names_unknown_id() -> None:
    check_set = load_check_set()

    assert "scope3_first_year" in {relief.id for relief in check_set.get("M1").allowed_reliefs}
    assert check_set.get("A2").inconsistency_types == ["T1"]
    with pytest.raises(KeyError, match="X9"):
        check_set.get("X9")


def test_duplicate_check_id_is_reported(yaml_data: dict[str, Any], tmp_path: Path) -> None:
    yaml_data["checks"][1]["id"] = "G1"

    with pytest.raises(CheckSetError, match="G1"):
        load_check_set(write_data(tmp_path, yaml_data))


def test_missing_check_id_is_reported(yaml_data: dict[str, Any], tmp_path: Path) -> None:
    yaml_data["checks"] = [check for check in yaml_data["checks"] if check["id"] != "A4"]

    with pytest.raises(CheckSetError, match="A4"):
        load_check_set(write_data(tmp_path, yaml_data))


def test_unexpected_check_id_is_reported(yaml_data: dict[str, Any], tmp_path: Path) -> None:
    yaml_data["checks"][-1]["id"] = "Z1"

    with pytest.raises(CheckSetError, match="Z1"):
        load_check_set(write_data(tmp_path, yaml_data))


def test_unknown_check_field_is_reported(yaml_data: dict[str, Any], tmp_path: Path) -> None:
    yaml_data["checks"][0]["foo"] = "bar"

    with pytest.raises(CheckSetError, match="foo"):
        load_check_set(write_data(tmp_path, yaml_data))


@pytest.mark.parametrize("queries", [["only one"], ["one", "two", "three", "four"]])
def test_query_count_must_be_two_or_three(
    yaml_data: dict[str, Any], tmp_path: Path, queries: list[str]
) -> None:
    yaml_data["checks"][0]["queries"] = queries

    with pytest.raises(CheckSetError, match="queries"):
        load_check_set(write_data(tmp_path, yaml_data))


def test_queries_cannot_duplicate_after_normalisation(
    yaml_data: dict[str, Any], tmp_path: Path
) -> None:
    yaml_data["checks"][0]["queries"] = ["Scope 1", "  scope   1 "]

    with pytest.raises(CheckSetError, match="queries"):
        load_check_set(write_data(tmp_path, yaml_data))


def test_min_searches_must_be_positive(yaml_data: dict[str, Any], tmp_path: Path) -> None:
    yaml_data["checks"][0]["min_searches"] = 0

    with pytest.raises(CheckSetError, match="min_searches"):
        load_check_set(write_data(tmp_path, yaml_data))


def test_preferred_documents_must_use_document_kind(
    yaml_data: dict[str, Any], tmp_path: Path
) -> None:
    yaml_data["checks"][0]["preferred_documents"] = ["pdf"]

    with pytest.raises(CheckSetError, match="preferred_documents"):
        load_check_set(write_data(tmp_path, yaml_data))


def test_t6_is_not_a_check_inconsistency_type(yaml_data: dict[str, Any], tmp_path: Path) -> None:
    yaml_data["checks"][0]["cross_document"] = True
    yaml_data["checks"][0]["inconsistency_types"] = ["T6"]

    with pytest.raises(CheckSetError, match="inconsistency_types"):
        load_check_set(write_data(tmp_path, yaml_data))


def test_non_cross_document_check_cannot_have_inconsistencies(
    yaml_data: dict[str, Any], tmp_path: Path
) -> None:
    check = yaml_data["checks"][0]
    check["inconsistency_types"] = ["T1"]

    with pytest.raises(CheckSetError, match=check["id"]):
        load_check_set(write_data(tmp_path, yaml_data))


def test_relief_ids_must_be_unique_per_check(yaml_data: dict[str, Any], tmp_path: Path) -> None:
    reliefs = yaml_data["checks"][8]["allowed_reliefs"]
    reliefs[1]["id"] = reliefs[0]["id"]

    with pytest.raises(CheckSetError, match=reliefs[0]["id"]):
        load_check_set(write_data(tmp_path, yaml_data))


def test_fact_names_must_be_unique_per_check(yaml_data: dict[str, Any], tmp_path: Path) -> None:
    facts = yaml_data["checks"][8]["facts"]
    facts[1]["name"] = facts[0]["name"]

    with pytest.raises(CheckSetError, match=facts[0]["name"]):
        load_check_set(write_data(tmp_path, yaml_data))


def test_blank_requirement_is_rejected(yaml_data: dict[str, Any], tmp_path: Path) -> None:
    yaml_data["checks"][0]["requirement"] = "   "

    with pytest.raises(CheckSetError, match="requirement"):
        load_check_set(write_data(tmp_path, yaml_data))


def test_invalid_yaml_is_wrapped(tmp_path: Path) -> None:
    path = tmp_path / "broken.yaml"
    path.write_text("checks: [\n", encoding="utf-8")

    with pytest.raises(CheckSetError) as error:
        load_check_set(path)

    assert isinstance(error.value.__cause__, yaml.YAMLError)


def test_missing_file_error_names_path(tmp_path: Path) -> None:
    path = tmp_path / "missing.yaml"

    with pytest.raises(CheckSetError, match=re.escape(str(path))):
        load_check_set(path)


def test_changing_file_content_changes_sha256(tmp_path: Path) -> None:
    raw = CHECKS_PATH.read_bytes()
    changed = raw.replace(b"2026.12.2", b"2026.12.3", 1)
    path = tmp_path / "checks.yaml"
    path.write_bytes(changed)

    assert load_check_set(path).sha256 != load_check_set().sha256


def test_scan_terms():
    expected = {
        "A1": [
            "disclaim*",
            "rely",
            "relied",
            "reliance",
            "undue reliance",
            "no responsibility",
            "not responsible",
            "accept no",
            "accepts no",
            "does not accept",
            "no liability",
            "warranty",
            "warranties",
            "no guarantee",
            "not a guarantee",
            "not guarantee*",
            "representation",
            "representations",
            "forward-looking",
            "forward looking",
            "no assurance",
            "accuracy or completeness",
            "completeness or accuracy",
            "important notice",
            "investment decision*",
            "errors or omissions",
            "read in conjunction",
        ],
        "A2": [
            "flood*",
            "bushfire*",
            "wildfire*",
            "storm*",
            "cyclone*",
            "hail*",
            "drought*",
            "heatwave*",
            "weather",
            "climate event*",
            "extreme weather",
            "severe weather",
            "weather event*",
            "weather-related",
            "natural peril*",
            "natural hazard*",
            "natural catastrophe*",
            "catastrophe claims",
            "catastrophe losses",
            "catastrophe experience",
            "east coast low",
            "inundation",
            "emergency assistance",
            "tropical",
        ],
        "A3": [
            "refer*",
            "see page*",
            "see section*",
            "see note*",
            "see paragraph*",
            "see the",
            "set out in",
            "outlined in",
            "described in",
            "detailed in",
            "provided within",
            "provided in",
            "further information",
            "available at",
            "available on",
            "www.",
            "http",
            "website",
            "incorporated by reference",
            "cross-reference*",
            "included in",
            "published on",
            "appendix",
        ],
    }
    for check in load_check_set().checks:
        assert check.terms == expected.get(check.id, [])


@pytest.mark.parametrize("cid, count", [("A1", 4), ("A2", 4), ("A3", 4), ("G1", 1)])
def test_invalid_scan_terms(cid, count):
    from pydantic import ValidationError

    check = load_check_set().get(cid)
    with pytest.raises(ValidationError, match="terms"):
        type(check).model_validate({**check.model_dump(), "terms": [str(i) for i in range(count)]})


def test_check_shapes():
    checks = load_check_set()
    special = {"A1": "absent", "A2": "every", "A3": "every"}
    for check in checks.checks:
        assert check.shape == special.get(check.id, "present")
        assert bool(check.precondition) == (check.id == "A2")


def test_disclaimer_sources_and_queries():
    a1 = load_check_set().get("A1")
    assert not any("RG 228" in ref for ref in a1.source.references)
    assert a1.queries == [
        "disclaimer should not be relied upon",
        "forward-looking statements important notice",
        "no representation or warranty responsibility accepted",
    ]


@pytest.mark.parametrize(
    "check_id,field",
    [("G1", "precondition"), ("A1", "precondition"), ("A1", "allowed_reliefs"), ("A1", "facts")],
)
def test_invalid_shape_fields(check_id, field):
    checks = load_check_set()
    check = checks.get(check_id)
    value = "When applicable" if field == "precondition" else getattr(checks.get("M1"), field)
    with pytest.raises(ValueError, match=field):
        type(check).model_validate(check.model_dump() | {field: value})
