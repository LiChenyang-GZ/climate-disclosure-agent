"""D99 is opt-in. All examples are synthetic, independent of report answer keys."""

import pytest
from pydantic import ValidationError

from cda.checks.assessment import Answer, Inventory, Key, assess, decide_status
from cda.checks.loader import load_check_set
from cda.checks.models import Check, element_status


def rules(cid="G1", **overrides):
    payload = load_check_set().get(cid).model_dump()
    payload["allowed_reliefs"] = []
    for e in payload["elements"]:
        e["precondition"] = None
        e["reliefs"] = []
        e["questions"] = overrides.get(e["id"], [{"text": e["text"]}])
    return Check.model_validate(payload)


def seen(key, ref="q1"):
    return Answer(key, "present", (ref,))


def governance():
    check = rules(
        **{
            "G1.4": [
                {"key": "channel", "text": "How informed?"},
                {"key": "frequency", "text": "How often?"},
            ]
        }
    )
    rows = [seen(Key(e.id)) for e in check.elements if e.id != "G1.4"]
    rows.append(seen(Key("G1.4", "channel"), "briefing"))
    return check, rows


FREQUENCY = Key("G1.4", "frequency")


def test_current_catalogue_and_d94_replay_are_unchanged():
    cs = load_check_set()
    assert len(cs.checks) == 15
    assert sum(len(c.elements) for c in cs.checks) == 60
    assert element_status([(True, "present"), (True, "unclear")]) == "partial_evidence"
    with pytest.raises(ValueError, match="D99"):
        assess(cs.get("G1"), [], search_complete=True)


# Methodology 25, section 1. A letter represents a distinct answer, in P/A/U/R/N order.
VALUES = {"P": "present", "A": "absent", "U": "unclear", "R": "relief", "N": "not_applicable"}
TABLE = {
    "not_applicable": "N",
    "evidence_found": "P R PR PN RN PRN",
    "no_evidence_found": "A AN",
    "partial_evidence": "PA AR PAR PAN ARN PARN",
    "needs_review": "U PU AU UR UN PAU PUR PUN AUR AUN URN PAUR PAUN PURN AURN PAURN",
}


@pytest.mark.parametrize(
    "letters, expected", [(v, status) for status, cases in TABLE.items() for v in cases.split()]
)
def test_all_31_nonempty_combinations(letters, expected):
    values = [VALUES[c] for c in letters]
    check = rules()
    assert decide_status(check, values) == expected
    assert decide_status(check, reversed(values)) == expected


def test_missing_answer_is_not_evidence_of_absence():
    check, rows = governance()
    result = assess(check, rows, search_complete=True)
    assert result.status == "needs_review"
    assert result.missing == ()
    assert result.answers[FREQUENCY].answer == "unclear"
    assert result.answers[FREQUENCY].reason == "missing_answer"


def test_known_gap_and_uncertainty_and_verified_quote_coexist():
    check, rows = governance()
    rows.append(Answer(FREQUENCY, "absent"))
    complete = assess(check, rows, search_complete=True)
    assert complete.status == "partial_evidence"
    assert complete.missing == (FREQUENCY,)
    rows[2] = Answer(Key("G1.3"), "unclear", reason="image_only")
    result = assess(check, rows, search_complete=True)
    assert result.status == "needs_review"
    assert result.missing == (FREQUENCY,)
    assert result.answers[Key("G1.3")].reason == "image_only"
    assert result.answers[Key("G1.4", "channel")].evidence == ("briefing",)
    assert result.needs_review
    assert assess(check, list(reversed(rows)), search_complete=True) == result


def test_insufficient_search_reopens_only_the_absence():
    check, rows = governance()
    result = assess(check, [*rows, Answer(FREQUENCY, "absent")], search_complete=False)
    assert result.status == "needs_review"
    assert result.missing == ()
    assert result.answers[FREQUENCY].reason == "insufficient_search"
    assert result.answers[Key("G1.1")] == rows[0]


def test_optional_problems_do_not_block_a4():
    result = assess(
        rules("A4"), [seen(Key("A4.1")), Answer(Key("A4.2"), "unclear")], search_complete=False
    )
    assert result.status == "evidence_found"
    assert not result.needs_review


@pytest.mark.parametrize("bad", ["duplicate", "unknown", "unverified", "unjustified_skip"])
def test_bad_rows_do_not_discard_valid_siblings(bad):
    check, rows = governance()
    extra = {
        "duplicate": [seen(FREQUENCY), Answer(FREQUENCY, "absent")],
        "unknown": [seen(FREQUENCY), seen(Key("G1.4", "invented"))],
        "unverified": [Answer(FREQUENCY, "present")],
        "unjustified_skip": [Answer(FREQUENCY, "not_applicable", ("q2",))],
    }[bad]
    result = assess(check, rows + extra, search_complete=True)
    assert result.status == "needs_review"
    assert result.answers[Key("G1.4", "channel")] == rows[-1]
    assert not result.missing


def targets():
    return rules(
        "M3",
        **{
            "M3.1": [{"key": "metric", "text": "Metric", "per": "target"}],
            "M3.2": [{"key": "period", "text": "Period", "per": "target"}],
            "M3.5": [
                {
                    "key": "gross",
                    "text": "Associated gross target",
                    "per": "target",
                    "condition": "net",
                }
            ],
        },
    )


def target_rows():
    return [seen(Key("M3." + n)) for n in ("3", "4", "6")] + [
        seen(Key("M3.1", "metric", "plant-a")),
        seen(Key("M3.2", "period", "plant-a")),
        seen(Key("M3.5", "gross", "plant-a")),
    ]


def test_omitted_object_reopens_its_own_questions():
    result = assess(
        targets(),
        target_rows(),
        search_complete=True,
        inventories={"target": Inventory(("plant-a", "plant-b"), complete=True)},
        conditions={("net", "plant-a"): (True, "net-a")},
    )
    assert result.status == "needs_review"
    assert result.answers[Key("M3.2", "period", "plant-b")].reason == "missing_answer"
    assert result.answers[Key("M3.5", "gross", "plant-b")].reason == "unknown_condition"
    assert result.answers[Key("M3.1", "metric", "plant-a")].answer == "present"


def test_object_seen_for_one_question_expands_the_rest():
    rows = [*target_rows(), seen(Key("M3.1", "metric", "new"))]
    result = assess(
        targets(),
        rows,
        search_complete=True,
        inventories={"target": Inventory(("plant-a",), complete=True)},
        conditions={("net", "plant-a"): (True, "net-a")},
    )
    assert result.answers[Key("M3.2", "period", "new")].answer == "unclear"
    assert result.answers[Key("M3.1", "metric", "new")].answer == "present"
    assert result.needs_review


@pytest.mark.parametrize(
    "inventory", [None, Inventory(()), Inventory((), complete=True), Inventory(("plant-a",))]
)
def test_unproven_roster_never_closes(inventory):
    result = assess(
        targets(),
        target_rows()[:3],
        search_complete=True,
        inventories={"target": inventory} if inventory else {},
    )
    assert result.status == "needs_review"


def test_proven_empty_object_set_needs_no_invented_target():
    result = assess(
        targets(),
        target_rows()[:3],
        search_complete=True,
        inventories={"target": Inventory((), complete=True, none_basis="no-targets")},
    )
    assert result.status == "evidence_found"
    assert result.answers[Key("M3.1", "metric", "*")].answer == "not_applicable"


def test_conditional_question_skipped_only_for_proven_false():
    kwargs = {
        "inventories": {"target": Inventory(("plant-a",), complete=True)},
        "search_complete": True,
    }
    rows = target_rows()[:-1]
    key = Key("M3.5", "gross", "plant-a")
    skipped = assess(
        targets(), rows, conditions={("net", "plant-a"): (False, "gross-only")}, **kwargs
    )
    assert skipped.status == "evidence_found"
    assert skipped.answers[key].evidence == ("gross-only",)
    assert assess(
        targets(), rows, conditions={("net", "plant-a"): (False, "")}, **kwargs
    ).needs_review
    assert assess(
        targets(), target_rows(), conditions={("net", "plant-a"): (False, "gross-only")}, **kwargs
    ).needs_review


def test_partial_relief_cannot_exempt_other_questions():
    payload = rules("S4").model_dump()
    payload["allowed_reliefs"] = [{"id": "inseparable", "description": "Cannot separate"}]
    payload["elements"][0]["questions"] = [
        {"key": "amount", "text": "Amount", "reliefs": ["inseparable"]},
        {"key": "effect", "text": "Qualitative explanation"},
    ]
    check = Check.model_validate(payload)
    amount = Key("S4.1", "amount")
    effect = Key("S4.1", "effect")
    rows = [seen(Key(e.id)) for e in check.elements[1:]]
    rows.append(Answer(amount, "relief", ("reason",), relief_id="inseparable"))
    result = assess(
        check,
        [*rows, Answer(effect, "absent")],
        search_complete=True,
        relief_bases={(amount, "inseparable"): "reason"},
    )
    assert result.status == "partial_evidence"
    assert result.missing == (effect,)
    assert result.answers[amount].relief_id == "inseparable"
    assert assess(
        check,
        [*rows, Answer(effect, "relief", ("reason",), relief_id="inseparable")],
        search_complete=True,
    ).needs_review
    assert assess(
        check,
        [*rows[:-1], Answer(amount, "relief", relief_id="inseparable"), seen(effect)],
        search_complete=True,
    ).needs_review


@pytest.mark.parametrize(
    "problem", ["duplicate", "empty", "unknown_relief", "mixed_versions", "legacy_condition"]
)
def test_reject_ambiguous_rule_contract(problem):
    data = rules().model_dump()
    e = data["elements"][0]
    q = {"key": "how", "text": "How?"}
    match problem:
        case "duplicate":
            e["questions"] = [q, q]
        case "empty":
            e["questions"] = []
        case "unknown_relief":
            e["questions"] = [dict(q, reliefs=["unlisted"])]
        case "mixed_versions":
            e.pop("questions")
        case "legacy_condition":
            e["precondition"] = "Old condition"
    with pytest.raises(ValidationError):
        Check.model_validate(data)


def test_confirmed_discrepancy_cannot_hide_review():
    check, rows = governance()
    result = assess(check, rows, search_complete=True, t3_discrepancy=True)
    assert result.status == "inconsistent"
    assert result.needs_review
    assert result.answers[FREQUENCY].answer == "unclear"


@pytest.mark.parametrize("cid", ["A1", "A3"])
def test_issue_precedes_incomplete_scan(cid):
    check = load_check_set().get(cid)
    assert decide_status(check, issue=True, review=True) == "issue_found"
    assert decide_status(check, review=True) == "needs_review"
    assert decide_status(check) == "no_issue_found"
    with pytest.raises(ValueError, match="precondition"):
        decide_status(check, triggered=False)


def test_a2_precondition_follows_coverage():
    check = load_check_set().get("A2")
    assert decide_status(check, triggered=False) == "not_applicable"
    assert decide_status(check, triggered=False, review=True) == "needs_review"
    assert decide_status(check) == "needs_review"
    assert decide_status(check, triggered=True) == "no_issue_found"


def test_optional_unknown_question_does_not_change_coverage():
    rows = [seen(Key("A4.1")), seen(Key("A4.2", "extra"))]
    assert assess(rules("A4"), rows, search_complete=True).status == "evidence_found"


def test_invalid_answer_never_counts_as_coverage():
    assert decide_status(rules(), ["unknown"]) == "needs_review"


def test_duplicate_roster_id_cannot_merge_two_targets():
    result = assess(
        targets(),
        target_rows(),
        search_complete=True,
        inventories={"target": Inventory(("plant-a", "plant-a"), complete=True)},
        conditions={("net", "plant-a"): (True, "net-a")},
    )
    assert result.status == "needs_review"


def test_post_scan_reason_does_not_change_raw_or_verified_answers():
    check, rows = governance()
    rows.append(seen(FREQUENCY))
    original = tuple(rows)
    base = assess(check, rows, search_complete=True)
    result = assess(check, rows, search_complete=True, review_reasons=["attachment_unverified"])
    assert base.status == "evidence_found"
    assert result.status == "needs_review"
    assert result.answers == base.answers
    assert result.review_reasons == ("attachment_unverified",)
    assert tuple(rows) == original


@pytest.mark.parametrize("proven_empty", [True, False])
def test_group_placeholders_are_visible_and_round_trip(proven_empty):
    check = targets()
    inv = Inventory((), complete=proven_empty, none_basis="none" if proven_empty else None)
    args = {"inventories": {"target": inv}, "search_complete": True}
    result = assess(check, target_rows()[:3], **args)
    assert {k.element_id for k in result.answers} == {e.id for e in check.elements}
    expected = "not_applicable" if proven_empty else "unclear"
    assert result.answers[Key("M3.2", "period", "*")].answer == expected
    assert assess(check, result.answers.values(), **args) == result


@pytest.mark.parametrize("condition", [True, False])
def test_not_applicable_requires_all_required_questions_to_be_skippable(condition):
    question = (
        {"text": "Progress", "condition": "has_plan"}
        if condition
        else {"text": "Progress", "per": "plan"}
    )
    check = rules("A4", **{"A4.1": [question]})
    result = assess(
        check,
        [],
        search_complete=True,
        conditions={("has_plan", "single"): (False, "none")},
        inventories={"plan": Inventory((), complete=True, none_basis="none")},
    )
    assert result.status == "not_applicable"
    assert check.allows_status(result.status)
    assert not targets().allows_status(result.status)


def test_confirmed_condition_with_all_answers():
    result = assess(
        targets(),
        target_rows(),
        search_complete=True,
        conditions={("net", "plant-a"): (True, "signed")},
        inventories={"target": Inventory(("plant-a",), complete=True)},
    )
    assert result.status == "evidence_found"


@pytest.mark.parametrize("proof", ["absent", "another_object", "different_quote", "correct"])
def test_relief_needs_verified_eligibility_for_this_question_and_object(proof):
    data = rules("M1").model_dump()
    data["allowed_reliefs"] = [{"id": "scope3_first_year", "description": "Initial application"}]
    data["elements"][2]["questions"] = [{"text": "Scope 3", "reliefs": ["scope3_first_year"]}]
    check = Check.model_validate(data)
    rows = [seen(Key(e.id)) for e in check.elements]
    k = Key("M1.3")
    rows[2] = Answer(k, "relief", ("declaration",), relief_id="scope3_first_year")
    key = Key("M1.3", "main", "other") if proof == "another_object" else k
    source = "different" if proof == "different_quote" else "declaration"
    bases = {} if proof == "absent" else {(key, "scope3_first_year"): source}
    result = assess(check, rows, search_complete=True, relief_bases=bases)
    if proof == "correct":
        assert result.status == "evidence_found"
    else:
        assert result.needs_review
        assert result.answers[k].reason == "unverified_relief"
        assert result.answers[k].evidence == ("declaration",)


@pytest.mark.parametrize(
    "row,reason",
    [
        (Answer(FREQUENCY, "present", ("r",), relief_id="wrong"), "unexpected_relief"),
        (Answer(FREQUENCY, "unclear"), "unspecified"),
        (Answer(FREQUENCY, "invented"), "invalid_answer"),
    ],
)
def test_reasons_use_stable_keys(row, reason):
    check, rows = governance()
    result = assess(check, rows + [row], search_complete=True)
    assert result.review_reasons == (f"{reason}:G1.4/frequency/single",)


@pytest.mark.parametrize(
    "key", [Key("G1.4", "frequency", "extra"), Key("G1.4", "frequency", ""), Key("M1.2")]
)
def test_unexpected_keys_do_not_silently_disappear(key):
    check, rows = governance()
    result = assess(check, rows + [seen(FREQUENCY), seen(key)], search_complete=True)
    assert result.needs_review
    assert key not in result.answers


@pytest.mark.parametrize("obj", ["single", "*", ""])
def test_reserved_or_empty_ids_are_not_real_objects(obj):
    result = assess(
        targets(),
        [*target_rows(), seen(Key("M3.1", "metric", obj))],
        search_complete=True,
        inventories={"target": Inventory(("plant-a",), complete=True)},
        conditions={("net", "plant-a"): (True, "basis")},
    )
    assert result.needs_review
    assert any(reason.startswith("invalid_object:") for reason in result.review_reasons)
