from uuid import uuid4

import pytest
from element_answers import answers

from cda.agent.finding import SubmitFinding
from cda.checks.loader import default_check_set

UID = str(uuid4())


def finding(status="evidence_found", evidence_ids=(UID,), fact_ids=()):
    return SubmitFinding.model_validate(
        {
            "status": status,
            "rationale": "Located",
            "missing_aspects": [],
            "elements": [],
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
    f.elements = element_finding(check_id, bool(f.evidence)).elements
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
    f.elements = element_finding("M1").elements
    f.elements[2].answer = "relief"
    f.elements[2].relief_id = "scope3_first_year"
    with pytest.raises(ValueError):
        f.check_rules(default_check_set().get(check_id))


def element_finding(check_id, cited=True):
    data = finding().model_dump()
    data["elements"] = answers(check_id, data["evidence"] if cited else [])
    data["evidence"] = []
    return SubmitFinding.model_validate(data)


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "duplicate",
        "unknown",
        "absent check",
        "every check",
        "present without evidence",
        "wrong relief",
        "relief without evidence",
        "no precondition",
        "na with evidence",
        "na without note",
        "absent",
        "unclear",
        "stray relief",
    ],
)
def test_invalid_element_answer(case):
    check_id = "M3"
    f = element_finding(check_id)
    first, last = f.elements[0], f.elements[-1]
    match case:
        case "missing":
            f.elements.pop()
        case "duplicate":
            last.id = first.id
        case "unknown":
            first.id = "M3.9"
        case "absent check" | "every check":
            check_id = "A1" if case == "absent check" else "A2"
            f.status = "no_issue_found"
        case "present without evidence":
            first.evidence = []
        case "wrong relief":
            last.answer = "relief"
            last.relief_id = "no_targets_set"
        case "relief without evidence":
            first.answer = "relief"
            first.relief_id = "no_targets_set"
            first.evidence = []
        case "no precondition":
            first.answer = "not_applicable"
            first.note = "No targets"
            first.evidence = []
        case "na with evidence":
            last.answer = "not_applicable"
            last.note = "No targets"
        case "na without note":
            last.answer = "not_applicable"
            last.evidence = []
        case "absent" | "unclear":
            first.answer = case
        case "stray relief":
            first.relief_id = "no_targets_set"
    with pytest.raises(ValueError):
        f.check_rules(default_check_set().get(check_id))


def test_fact_citing_only_element():
    f = element_finding("M1")
    f.facts = finding(fact_ids=(UID, str(uuid4()))).facts
    check = default_check_set().get("M1")
    for fact in f.facts:
        fact.name = check.facts[0].name
    assert f.drop_uncited_facts() == 1
    assert f.facts[0].unit_id == UID
    f.check_rules(check)


@pytest.mark.parametrize(
    "required,optional,expected",
    [
        (["present", "present"], [], "evidence_found"),
        (["absent", "absent"], [], "no_evidence_found"),
        (["present", "absent"], [], "partial_evidence"),
        (["present", "relief"], [], "evidence_found"),
        (["present", "unclear"], [], "partial_evidence"),
        (["present"], ["absent"], "evidence_found"),
        (["present", "not_applicable"], [], "evidence_found"),
        (["not_applicable"], ["present"], "not_applicable"),
    ],
)
def test_decision_table(required, optional, expected):
    from cda.checks.models import element_status

    assert (
        element_status([(True, a) for a in required] + [(False, a) for a in optional]) == expected
    )


@pytest.mark.parametrize("method", ["worker", "B", "LC"])
@pytest.mark.parametrize("cid", ["G1", "M1", "A1"])
def test_element_prompts(method, cid):
    from cda.agent.prompts import render, render_lc, render_method_b

    check = default_check_set().get(cid)
    user = {
        "worker": render(check, 4),
        "B": render_method_b(check, []),
        "LC": render_lc(check, ""),
    }[method][-1]
    assert "\r" not in user
    if cid == "A1":
        assert "Elements: none (answer the check as a whole)" in user
    for e in check.elements:
        row = next(line for line in user.splitlines() if e.id in line)
        assert "required" in row and e.text in row and all(r in row for r in e.reliefs)


@pytest.mark.parametrize("hit", [True, False])
@pytest.mark.parametrize("cid", ["G1", "A1", "A2"])
def test_demo_submission_matches_check(cid, hit):
    import json

    from cda.agent.prompts import render
    from cda.llm.fake import _finding
    from cda.llm.types import Message

    check = default_check_set().get(cid)
    _, user = render(check, 4)
    hits = [{"unit_id": UID, "snippet": "climate risk"}] if hit else []
    data = _finding([Message("user", user), Message("tool", json.dumps({"data": {"hits": hits}}))])
    result = SubmitFinding.model_validate(data)
    result.check_rules(check)
    assert [a.id for a in result.elements] == [e.id for e in check.elements]
    for a in result.elements:
        assert a.answer == ("present" if hit else "absent")
        assert [e.quote for e in a.evidence] == (["climate risk"] if hit else [])


@pytest.mark.parametrize("field", ["elements", "evidence", "note", "role"])
def test_strict_element_limits(field):
    data = element_finding("G1").model_dump()
    element = data["elements"][0]
    if field == "elements":
        data["elements"].append(element)
    elif field == "evidence":
        element["evidence"] *= 6
    elif field == "note":
        element["note"] = "x" * 501
    else:
        element["evidence"][0]["role"] = "side_a"
    with pytest.raises(ValueError):
        SubmitFinding.model_validate(data)
