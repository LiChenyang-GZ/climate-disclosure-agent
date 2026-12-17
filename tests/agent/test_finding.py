from uuid import uuid4

import pytest

from cda.agent.finding import SubmitFinding
from cda.checks.loader import default_check_set

UID = str(uuid4())


def finding(status="evidence_found", evidence_ids=(UID,), fact_ids=()):
    return SubmitFinding.model_validate(
        {
            "status": status,
            "rationale": "Located",
            "missing_aspects": [],
            "relief_applied": False,
            "relief_id": None,
            "evidence": [
                {"unit_id": u, "quote": "climate risk", "role": "supports"} for u in evidence_ids
            ],
            "facts": [
                {
                    "name": "amount",
                    "value": 1,
                    "unit": None,
                    "scope": None,
                    "year": None,
                    "unit_id": u,
                    "raw": str(i),
                }
                for i, u in enumerate(fact_ids)
            ],
        }
    )


def test_drops_only_uncited_facts():
    f = finding(fact_ids=(UID, str(uuid4()), UID.upper()))
    assert f.drop_uncited_facts() == 1
    assert [x.raw for x in f.facts] == ["0", "2"]  # same UUID in another case still cites


def test_nothing_to_drop():
    f = finding(fact_ids=(UID,))
    assert f.drop_uncited_facts() == 0 and len(f.facts) == 1


@pytest.mark.parametrize("evidence_ids", [(), (UID,)])
def test_no_evidence_status_keeps_its_rule(evidence_ids):
    f = finding(status="no_evidence_found", evidence_ids=evidence_ids, fact_ids=(UID,))
    assert f.drop_uncited_facts() == 0 and len(f.facts) == 1


PRESENT = ("evidence_found", "partial_evidence", "no_evidence_found", "inconsistent")
ISSUES = ("issue_found", "no_issue_found")
EVERY = (*ISSUES, "not_applicable")


@pytest.mark.parametrize("check_id,allowed", [("G1", PRESENT), ("A1", ISSUES), ("A2", EVERY)])
@pytest.mark.parametrize("status", [*PRESENT, *EVERY])
def test_status_by_shape(check_id, allowed, status):
    check = default_check_set().get(check_id)
    f = finding(status, () if status in ("no_evidence_found", "not_applicable") else (UID,))
    if status in ("partial_evidence", "issue_found"):
        f.missing_aspects = ["Missing risk"]
    if status == "inconsistent":
        f.evidence[0].role = "side_a"
        f.evidence.append(f.evidence[0].model_copy(update={"role": "side_b"}))
    if status in allowed:
        f.check_rules(check)
    else:
        with pytest.raises(ValueError):
            f.check_rules(check)


@pytest.mark.parametrize("ids,issues", [((), ["Disclaimer"]), ((UID,), []), ((UID,), [" "])])
def test_issue_requires_quote_and_named_issue(ids, issues):
    f = finding("issue_found", ids)
    f.missing_aspects = issues
    with pytest.raises(ValueError):
        f.check_rules(default_check_set().get("A1"))


def test_issue_with_only_side_a():
    f = finding("issue_found")
    f.evidence[0].role = "side_a"
    f.missing_aspects = ["No matching risk"]
    f.check_rules(default_check_set().get("A2"))


@pytest.mark.parametrize(
    "check_id,ids,facts", [("A3", (), ()), ("A2", (UID,), ()), ("A2", (), (UID,))]
)
def test_not_applicable_requires_precondition_and_no_citations(check_id, ids, facts):
    f = finding("not_applicable", ids, facts)
    f.drop_uncited_facts()
    with pytest.raises(ValueError):
        f.check_rules(default_check_set().get(check_id))


def test_no_issue_without_evidence_forbids_facts():
    f = finding("no_issue_found", (), (UID,))
    f.drop_uncited_facts()
    with pytest.raises(ValueError):
        f.check_rules(default_check_set().get("A2"))


@pytest.mark.parametrize("check_id", ["A1", "A2"])
def test_no_relief_on_issue_checks(check_id):
    f = finding("no_issue_found")
    f.relief_applied = True
    f.relief_id = "scope3_first_year"
    with pytest.raises(ValueError):
        f.check_rules(default_check_set().get(check_id))
