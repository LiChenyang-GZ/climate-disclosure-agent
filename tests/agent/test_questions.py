"""Vertical D99 examples use an in-memory catalogue and network-free submissions."""

import json
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, update
from test_run import change, execute, row
from test_run import run_env as run_env  # noqa: PLC0414
from test_worker import UID, turn
from test_worker import harness as harness  # noqa: PLC0414

from cda.agent.finding import SubmitFinding, SubmitQuestions, submission_tool
from cda.agent.prompts import prompt_sha256, render, render_lc, render_method_b
from cda.agent.run_graph import resume_run
from cda.agent.worker_graph import run_worker
from cda.api.export import export_response
from cda.api.routes.findings import ReviewInput, review
from cda.api.service import finding_detail, finding_rows
from cda.checks.assessment import Inventory
from cda.checks.loader import load_check_set
from cda.checks.models import CheckSet
from cda.db.models import CheckSet as StoredRules
from cda.db.models import Finding
from cda.llm.fake import DemoFakeLLM, FakeLLM, FakeTurn
from cda.llm.types import Message
from cda.methods.long_context import LongContextPack, run_long_context
from cda.methods.scan import run_prompt_sha256
from cda.methods.single_call import run_single_call
from cda.runner.claim import claim_next
from cda.runner.replay import ReplayRefused, replay_run
from cda.verify.evidence import EvidenceCheck


def catalogue():
    data = load_check_set().model_dump()
    data.update(version="questions-test", sha256="d" * 64)
    for check in data["checks"]:
        if check["id"] not in ("G1", "M3"):
            continue
        check["allowed_reliefs"] = []
        for e in check["elements"]:
            e.update(reliefs=[], precondition=None)
            if e["id"] == "G1.4":
                e["questions"] = [
                    {"key": "method", "text": "How informed?"},
                    {"key": "frequency", "text": "How often?"},
                ]
            else:
                e["questions"] = [
                    {"text": e["text"], "per": "targets" if check["id"] == "M3" else None}
                ]
    return CheckSet.model_validate(data)


def submission(cid="G1", uid=UID):
    rows = [
        {
            "id": e.id,
            "question": q.key,
            "answer": "present",
            "refs": [7],
            "relief_id": None,
            "note": None,
        }
        for e in catalogue().get(cid).elements
        for q in e.questions
    ]
    return {
        "status": "evidence_found",
        "rationale": "Located",
        "objects": [{"object_id": "single" if cid == "G1" else "Plant A", "answers": rows}],
        "evidence": [{"id": 7, "unit_id": uid, "quote": "climate risk", "role": "supports"}],
        "facts": [],
    }


def answers(data):
    return data["objects"][0]["answers"]


def mixed(uid=UID):
    data = submission(uid=uid)
    answers(data)[2].update(answer="unclear", refs=[], note="unreadable diagram")
    answers(data)[4].update(answer="absent", refs=[], note="frequency missing")
    return data


def script(data):
    return [turn("keyword_search", {"query": f"climate {n}"}) for n in range(4)] + [turn(args=data)]


async def run(harness, data, *, complete=True, **kwargs):
    cs = catalogue()
    deps, llm, *_ = harness(script(data) if complete else [turn(args=data)], **kwargs)
    result = await run_worker(deps, cs.get("G1"), cs)
    assert len(llm.requests) == (5 if complete else 1)
    return result


def values(result):
    return {(e.id, e.question_key, e.object_id): e.answer for e in result.elements}


async def test_demo_and_tool_schemas_follow_catalogue(harness):
    deps, _, legacy, _ = harness([])
    current = catalogue().get("G1")
    fake = DemoFakeLLM(deps.models)
    for check, schema, other in [
        (legacy, SubmitFinding, SubmitQuestions),
        (current, SubmitQuestions, SubmitFinding),
    ]:
        system, user = render(check, 4)
        spec = submission_tool(check)
        assert spec.args_model is schema
        reply = await fake.complete(
            messages=[Message("system", system), Message("user", user)],
            tools=[spec],
            model_key="sol",
        )
        raw = reply.message.tool_calls[0].arguments
        parsed = schema.model_validate_json(raw)
        with pytest.raises(ValueError):
            other.model_validate_json(raw)
        if isinstance(parsed, SubmitQuestions):
            assert len(parsed.objects[0].answers) == 7


def test_question_prompts_are_shared_and_opt_in():
    check = catalogue().get("G1")
    for prompt in [render(check, 4), render_method_b(check, []), render_lc(check, "text")]:
        assert "frequency" in prompt[-1] and "How often?" in prompt[-1]
        assert "refs" in prompt[0] and "answer every listed element exactly once" not in prompt[0]
    assert "answer every listed element exactly once" in render(load_check_set().get("G1"), 4)[0]


def test_new_prompt_changes_are_isolated_from_historical_runs(monkeypatch):
    legacy = load_check_set()
    new = catalogue()
    before = run_prompt_sha256("A", new)
    assert before != run_prompt_sha256("A", legacy) == prompt_sha256()
    monkeypatch.setattr("cda.agent.prompts._QUESTION_SUBMISSION", "Updated instructions")
    assert run_prompt_sha256("A", new) != before
    assert run_prompt_sha256("A", legacy) == prompt_sha256()


async def test_mixed_and_repaired_diagram(harness):
    data = mixed()
    first = await run(harness, data)
    assert first.status == "needs_review"
    assert first.review_reasons == ["unreadable diagram:G1.3/main/single"]
    assert first.missing_aspects == ["G1.4/frequency/single"]
    assert first.elements[3].evidence[0].ok
    answers(data)[2].update(answer="present", note=None, refs=[7])
    answers(data).reverse()
    repaired = await run(harness, data)
    assert repaired.status == "partial_evidence" and not repaired.review_reasons
    assert repaired.missing_aspects == first.missing_aspects
    assert values(repaired) == values(first) | {("G1.3", "main", "single"): "present"}


async def test_insufficient_search_keeps_raw_answer(harness):
    result = await run(harness, mixed(), complete=False)
    assert result.status == "needs_review" and not result.missing_aspects
    assert "insufficient_search:G1.4/frequency/single" in result.review_reasons
    assert result.raw_answers["objects"][0]["answers"][4]["answer"] == "absent"


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "bad",
        "duplicate",
        "invalid_uuid",
        "over_limit",
        "missing_quote",
        "malformed_duplicate",
    ],
)
async def test_bad_reference_is_local(harness, case):
    data = submission()
    answers(data)[4]["refs"] = [7, 3]
    entry = dict(data["evidence"][0], id=3)
    if case == "bad":
        data["evidence"].append(dict(entry, quote="fabricated"))
    elif case == "duplicate":
        data["evidence"].extend([entry, entry])
    elif case in ("missing_quote", "malformed_duplicate"):
        if case == "malformed_duplicate":
            data["evidence"].append(entry)
        data["evidence"].append({"id": 3, "unit_id": UID, "role": "supports"})
    elif case == "invalid_uuid":
        data["evidence"].append(dict(entry, unit_id="invalid"))
    elif case == "over_limit":
        data["evidence"].extend(dict(entry, id=n) for n in range(1, 6))
        answers(data)[4]["refs"] = [1, 2, 3, 4, 5, 7]
    result = await run(harness, data)
    assert result.status == "needs_review" and len(result.review_reasons) == 1
    assert result.elements[4].answer == "unclear"
    assert result.elements[3].answer == "present" and result.elements[3].evidence[0].ok
    assert result.elements[4].evidence and all(e.ok for e in result.elements[4].evidence)
    assert result.raw_answers["objects"][0]["answers"][4]["answer"] == "present"


@pytest.mark.parametrize("case", ["unknown", "duplicate", "omitted"])
async def test_invalid_answer_does_not_erase_other_answers(harness, case):
    data = submission()
    if case == "unknown":
        answers(data).append(dict(answers(data)[0], question="unknown"))
    elif case == "duplicate":
        answers(data).append(answers(data)[0])
    else:
        answers(data).pop(0)
    result = await run(harness, data)
    assert result.status == "needs_review" and not result.missing_aspects
    assert result.elements[1].answer == "present"


async def test_legacy_agent_truncated_search_keeps_running(harness):
    deps, llm, check, cs = harness(
        [turn("keyword_search", {"query": "risk"}, finish_reason="max_output_tokens"), turn()]
    )
    result = await run_worker(deps, check, cs)
    assert result.status == "evidence_found" and len(llm.requests) == 2


async def test_legacy_single_call_truncated_text_is_invalid(harness):
    deps, _, check, _ = harness([FakeTurn(content="partial", finish_reason="max_output_tokens")])
    result = await run_single_call(
        deps,
        check,
        [],
        context_ids={UID},
        search_complete=True,
        verifier=AsyncMock(),
        recorder=AsyncMock(),
    )
    assert (result.status, result.needs_review_reason) == ("error", "invalid_output")


@pytest.mark.parametrize("payload", [None, "{"])
async def test_truncated_agent_never_closes_check(harness, payload):
    cs = catalogue()
    deps, llm, *_ = harness([turn(args=payload or submission(), finish_reason="max_output_tokens")])
    result = await run_worker(deps, cs.get("G1"), cs)
    assert result.status == "needs_review" and "output_truncated" in result.review_reasons
    assert len(llm.requests) == 1
    if payload is None:
        assert len(result.elements) == 7


async def single(harness, data, cid="G1", *, aliases=None, finish=None, **kwargs):
    deps, _, *_ = harness([turn(args=data, finish_reason=finish)], **kwargs)

    async def verify(conn, **kw):
        return [
            EvidenceCheck(i.unit_id, i.quote, i.role, True, "ok", False, 1, uuid4())
            for i in kw["items"]
        ]

    return await run_single_call(
        deps,
        catalogue().get(cid),
        [],
        context_ids={UID},
        aliases=aliases,
        search_complete=True,
        verifier=verify,
        recorder=AsyncMock(),
    )


@pytest.mark.parametrize("alias", ["u2", UID, "bogus"])
async def test_lc_rejects_unknown_or_out_of_context_alias_locally(harness, alias):
    data = submission(uid="u1")
    data["evidence"].insert(0, dict(data["evidence"][0], id=8, unit_id=alias))
    answers(data)[4]["refs"] = [8]
    result = await single(harness, data, aliases={"u1": UUID(UID), "u2": uuid4()})
    assert result.status == "needs_review" and len(result.review_reasons) == 1
    assert result.elements[3].evidence[0].unit_id == UUID(UID)
    assert result.elements[4].answer == "unclear" and not result.elements[4].evidence


@pytest.mark.parametrize("scope", ["pack", "sustainability"])
async def test_lc_unseen_parts_cannot_establish_absence(harness, monkeypatch, scope):
    cs = catalogue()
    data = submission("M3", "u1")
    answers(data)[0].update(answer="absent", refs=[])
    deps, _, *_ = harness([turn(args=data)], inventories={"targets": Inventory(("Plant A",), True)})
    deps.method = "LC"
    parts = {"climate", "unreadable"} if scope == "pack" else {"climate"}
    deps.lc_pack = LongContextPack(
        [{"part_id": "climate"}], {"u1": UUID(UID)}, parts, "[u1] climate risk"
    )
    monkeypatch.setattr("cda.methods.long_context.record_call", AsyncMock())
    monkeypatch.setattr(
        "cda.methods.long_context.verify_evidence",
        AsyncMock(
            return_value=[
                EvidenceCheck(UUID(UID), "climate risk", "supports", True, "ok", False, 1, uuid4())
            ]
        ),
    )
    result = await run_long_context(deps, cs.get("M3"), cs, scope=scope)
    assert result.status == "needs_review" and not result.missing_aspects
    assert result.review_reasons == ["insufficient_search:M3.1/main/Plant A"]
    assert result.elements[1].answer == "present"


async def test_model_citation_number_cannot_certify_empty_inventory(harness):
    data = submission("M3")
    data["objects"] = []
    result = await single(harness, data, "M3", inventories={"targets": Inventory((), True, "7")})
    assert result.status == "needs_review"
    assert all(e.answer == "unclear" and not e.evidence for e in result.elements)


@pytest.mark.parametrize("valid", [True, False])
async def test_empty_inventory_requires_independent_evidence(harness, valid):
    data = submission("M3")
    data.update(objects=[], evidence=[])
    basis = EvidenceCheck(
        UUID(UID),
        "No voluntary or mandatory targets.",
        "supports",
        valid,
        "ok" if valid else "quote_not_found",
        False,
        1,
        uuid4(),
    )
    result = await single(
        harness,
        data,
        "M3",
        inventories={"targets": Inventory((), True, "roster")},
        inventory_bases={("targets", "roster"): basis},
    )
    if valid:
        assert result.status == "not_applicable"
        assert all(e.evidence[0].quote == basis.quote for e in result.elements)
    else:
        assert result.status == "needs_review"


async def test_invalid_empty_inventory_basis_does_not_skip_targets(harness):
    data = submission("M3")
    data["objects"] = []
    result = await single(harness, data, "M3", inventories={"targets": Inventory((), True, "99")})
    assert result.status == "needs_review" and result.elements[0].answer == "unclear"


async def test_lc_bad_alias_is_never_the_nil_unit(harness):
    data = submission(uid="u1")
    data["evidence"].append(dict(data["evidence"][0], id=9, unit_id="invented"))
    answers(data)[1]["refs"] = [9]
    deps, *_ = harness([turn(args=data)])

    async def verify(conn, **kw):
        return [
            EvidenceCheck(i.unit_id, i.quote, i.role, True, "ok", False, 1, uuid4())
            for i in kw["items"]
        ]

    result = await run_single_call(
        deps,
        catalogue().get("G1"),
        [],
        context_ids={UID, str(UUID(int=0))},
        aliases={"u1": UUID(UID), "u2": UUID(int=0)},
        search_complete=True,
        verifier=verify,
        recorder=AsyncMock(),
    )
    assert result.elements[1].answer == "unclear" and not result.elements[1].evidence
    assert result.elements[0].answer == "present"


async def test_truncated_single_call(harness):
    result = await single(harness, submission(), finish="max_output_tokens")
    assert result.status == "needs_review" and "output_truncated" in result.review_reasons


async def test_ten_targets_share_numbered_citations_without_clipping(harness):
    data = submission("M3")
    ids = tuple(f"Facility {n}" for n in range(10))
    data["objects"] = [{"object_id": name, "answers": answers(data)} for name in reversed(ids)]
    result = await single(harness, data, "M3", inventories={"targets": Inventory(ids, True)})
    assert result.status == "evidence_found" and len(result.elements) == 60
    assert all(e.evidence[0].unit_id == UUID(UID) for e in result.elements)


async def test_second_target_missing(harness):
    result = await single(
        harness,
        submission("M3"),
        "M3",
        inventories={"targets": Inventory(("Plant A", "Plant B"), True)},
    )
    assert result.status == "needs_review" and not result.missing_aspects
    assert values(result)["M3.2", "main", "Plant A"] == "present"
    assert values(result)["M3.2", "main", "Plant B"] == "unclear"
    assert "missing_answer:M3.2/main/Plant B" in result.review_reasons


async def test_model_cannot_certify_inventory(harness):
    result = await single(harness, submission("M3"), "M3")
    assert result.status == "needs_review"
    assert result.review_reasons == ["unresolved_inventory:targets"]


@pytest.mark.db
async def test_failed_citation_stays_local_and_auditable(run_env, monkeypatch):
    engine, rid, deps, _, user = run_env
    actor = {"id": user}
    cs = catalogue()
    monkeypatch.setattr("cda.agent.run_graph.load_check_set", lambda: cs)
    async with engine.begin() as conn:
        await conn.execute(
            StoredRules.__table__.insert().values(version=cs.version, yaml_sha256=cs.sha256)
        )
    await change(
        run_env,
        method="LC",
        check_set_version=cs.version,
        check_ids=["G1"],
        prompt_sha256=run_prompt_sha256("LC", cs),
    )
    data = submission(uid="u1")
    data["evidence"].extend(
        [
            dict(data["evidence"][0], id=3, quote="fabricated words"),
            dict(data["evidence"][0], id=4, unit_id="u999", quote="outside context"),
        ]
    )
    answers(data)[4]["refs"] = [7, 3, 4]
    deps.llm = FakeLLM([turn(args=data)], deps.models)
    assert await execute(run_env) == "waiting_review"
    run = dict(await row(run_env))
    async with engine.connect() as conn:
        (summary,) = await finding_rows(conn, actor, rid)
        detail = await finding_detail(conn, actor, summary["id"])
        method, frequency = detail["elements"][3]["questions"]
        assert frequency["answer"] == "unclear" and method["answer"] == "present"
        assert {e["quote"]: e["verified"] for e in frequency["evidence"]} == {
            "climate risk": True,
            "fabricated words": False,
        }
        assert all(e["verified"] for e in method["evidence"] + detail["evidence"])
        assert summary["evidence_count"] == len(detail["evidence"])
        assert (
            await conn.scalar(select(Finding.raw_answers).where(Finding.id == summary["id"]))
        ) == data
        assert "raw_answers" not in detail and "raw_answers" not in summary
        for fmt in ("md", "csv", "json"):
            report = bytes((await export_response(conn, actor, run, fmt)).body).decode()
            assert "outside context" not in report and "fabricated words" in report
            assert ("Unverified quote" if fmt == "md" else "false") in report


@pytest.mark.db
async def test_question_run_review_exports_and_replay(run_env, monkeypatch):
    engine, rid, deps, llm, user = run_env
    actor = {"id": user, "handle": "runner", "role": "lead"}
    cs = catalogue()
    monkeypatch.setattr("cda.agent.run_graph.load_check_set", lambda: cs)
    monkeypatch.setattr("cda.runner.replay.load_check_set", lambda: cs)
    async with engine.begin() as conn:
        await conn.execute(
            StoredRules.__table__.insert().values(version=cs.version, yaml_sha256=cs.sha256)
        )
    await change(
        run_env,
        check_set_version=cs.version,
        check_ids=["G1"],
        prompt_sha256=run_prompt_sha256("A", cs),
    )
    deps.llm = FakeLLM(script(mixed(str(llm.unit))), deps.models)
    assert await execute(run_env) == "waiting_review"
    run = dict(await row(run_env))
    async with engine.begin() as conn:
        assert (
            await conn.scalar(select(StoredRules.snapshot).where(StoredRules.version == cs.version))
        )["version"] == cs.version
        (summary,) = await finding_rows(conn, actor, rid)
        assert (summary["elements_met"], summary["elements_required"]) == (4, 6)
        fid = summary["id"]
        detail = await finding_detail(conn, actor, fid)
        assert "raw_answers" not in detail and "raw_answers" not in summary
        original = await conn.scalar(select(Finding.raw_answers).where(Finding.id == fid))
        assert original["objects"][0]["answers"][2]["answer"] == "unclear"
        group = detail["elements"][3]
        assert "answer" not in group
        method, frequency = group["questions"]
        assert method["text"] == "How informed?" and method["evidence"][0]["verified"]
        assert frequency["answer"] == "absent" and not frequency["evidence"]
        assert detail["missing_aspects"] == ["G1.4/frequency/single"]
        for fmt in ["md", "json", "csv"]:
            content = bytes((await export_response(conn, actor, run, fmt)).body).decode()
            assert "frequency" in content and "unreadable diagram" in content
            assert "climate risk" in content and "raw_answers" not in content
        # An independent, higher-priority conclusion cannot resolve the diagram.
        await conn.execute(update(Finding).where(Finding.id == fid).values(status="inconsistent"))
        result = await export_response(conn, actor, run, "json")
        assert json.loads(bytes(result.body))["header"]["awaiting_review"] == 1
    assert await claim_next(engine, "test", 30) is None
    assert await resume_run(engine, rid, deps=deps) == "waiting_review"
    async with engine.begin() as conn:
        await review(
            fid, ReviewInput(decision="accept", note="Diagram checked", version=1), conn, actor
        )
        assert (await finding_detail(conn, actor, fid))["elements"] == detail["elements"]
    assert await claim_next(engine, "test", 30) == rid
    assert await resume_run(engine, rid, deps=deps) == "final"
    report = await replay_run(engine, rid, embedder=deps.embedder, checkpointer=deps.checkpointer)
    assert report.misses == 0 and report.status == "waiting_review"
    async with engine.begin() as conn:
        (replayed,) = await finding_rows(conn, actor, report.run_id)
        assert (await finding_detail(conn, actor, replayed["id"]))["elements"][3]["questions"][1][
            "answer"
        ] == "absent"
        await conn.execute(
            update(StoredRules)
            .where(StoredRules.version == cs.version)
            .values(yaml_sha256="e" * 64)
        )
    with pytest.raises(ReplayRefused):
        await replay_run(engine, rid, embedder=deps.embedder, checkpointer=deps.checkpointer)


@pytest.mark.db
@pytest.mark.parametrize("method", ["B", "LC", "C"])
async def test_known_target_with_no_answers_roundtrips(run_env, monkeypatch, method):
    engine, rid, deps, llm, user = run_env
    cs = catalogue()
    monkeypatch.setattr("cda.agent.run_graph.load_check_set", lambda: cs)
    async with engine.begin() as conn:
        await conn.execute(
            StoredRules.__table__.insert().values(version=cs.version, yaml_sha256=cs.sha256)
        )
    await change(
        run_env,
        method=method,
        check_set_version=cs.version,
        check_ids=["M3"],
        prompt_sha256=run_prompt_sha256(method, cs),
    )
    data = submission("M3", "u1" if method == "LC" else str(llm.unit))
    data["objects"].append({"object_id": "Plant B", "answers": []})
    deps.llm = FakeLLM([turn(args=data)], deps.models)
    assert await execute(run_env) == "waiting_review"
    async with engine.connect() as conn:
        actor = {"id": user}
        (summary,) = await finding_rows(conn, actor, rid)
        detail = await finding_detail(conn, actor, summary["id"])
        assert (summary["elements_met"], summary["elements_required"]) == (0, 6)
        assert "missing_answer:M3.1/main/Plant B" in detail["review_reasons"]
        for group in detail["elements"]:
            a, b = group["questions"]
            assert a["object_id"] == "Plant A" and a["answer"] == "present" and a["evidence"]
            assert b["object_id"] == "Plant B" and b["answer"] == "unclear" and not b["evidence"]
    assert len(deps.llm.requests) == 1


@pytest.mark.db
async def test_hash_mismatch_prevents_execution(run_env):
    async with run_env[0].begin() as conn:
        await conn.execute(update(StoredRules).values(yaml_sha256="e" * 64))
    assert await execute(run_env) == "failed"
    assert (await row(run_env)).error == "check_set_changed" and not run_env[3].calls
