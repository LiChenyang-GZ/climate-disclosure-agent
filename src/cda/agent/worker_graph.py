"""Explicit LangGraph worker for one disclosure check."""

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, TypedDict
from uuid import UUID

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from sqlalchemy.ext.asyncio import AsyncConnection

from cda.agent.budget import Budget
from cda.agent.finding import SubmitFinding, SubmitQuestions, submission_tool
from cda.agent.history import shorten_history, unit_ids_of, units_already_read
from cda.agent.hooks import EventSink, noop_sink
from cda.agent.nosevidence import accept
from cda.agent.prompts import render
from cda.agent.state import ElementResult, WorkerResult, WorkerState
from cda.checks.assessment import Inventory, Key, assess
from cda.checks.models import Check, CheckSet, element_status, normalise_query
from cda.indexing.embed import Embedder
from cda.llm.calls import record_call
from cda.llm.client import LLMClient, parse_tool_call
from cda.llm.cost import ModelTable, cost_usd, estimate_tokens, max_cost_usd
from cda.llm.types import (
    LLMAuthError,
    LLMBadRequest,
    LLMRetryExhausted,
    Message,
    ToolArgsError,
    ToolSpec,
)
from cda.tools.context import ToolContext
from cda.tools.registry import run_tool, tools_for
from cda.verify.evidence import EvidenceCheck, EvidenceItem, verify_evidence

logger = logging.getLogger(__name__)


@dataclass
class WorkerDeps:
    llm: LLMClient
    models: ModelTable
    model_key: str
    seed: int | None
    conn: AsyncConnection
    user_id: UUID
    pack_id: UUID
    run_id: UUID
    method: Literal["A", "B", "C", "LC"]
    embedder: Embedder | None
    budget: Budget
    emit: EventSink = noop_sink
    lc_pack: Any = None
    # Independent, post-submission coverage. Never put these objects in a prompt.
    inventories: dict[str, Inventory] | None = None
    inventory_bases: dict[tuple[str, str], EvidenceCheck] | None = None
    step_cap: int = 20  # D15
    token_cap: int = 300_000  # D79
    max_output_tokens: int = 2000
    tool_timeout_s: float = 10.0
    excluded_documents: frozenset[UUID] = frozenset()  # D83
    keep_tool_results: int = 3  # D15, D59: newer tool results stay in full


class GraphState(TypedDict):
    worker: WorkerState


def _finish(
    s: WorkerState,
    check: Check,
    status: str,
    reason: str | None = None,
    confidence: Literal["high", "low"] | None = None,
) -> None:
    f = s.submission if status not in {"error", "not_checked"} else None
    elements = []
    missing = f.missing_aspects if f else []
    if f and check.elements:
        # Split the ordered verification results before restoring catalogue order.
        offset = len(f.evidence)
        by_id = {}
        for answer in f.elements:
            end = offset + len(answer.evidence)
            by_id[answer.id] = (answer, s.evidence[offset:end])
            offset = end
        missing = []
        for element in check.elements:
            answer, quotes = by_id[element.id]
            elements.append(
                ElementResult(
                    element.id,
                    element.required,
                    answer.answer,
                    answer.relief_id,
                    answer.note,
                    quotes,
                )
            )
            if element.required and answer.answer in {"absent", "unclear"}:
                missing.append(f"{element.id} {element.text}")
    s.result = WorkerResult(
        check_id=check.id,
        status=status,
        confidence=confidence,
        rationale=f.rationale if f else (s.error_detail or "") if status == "error" else "",
        missing_aspects=missing,
        relief_applied=any(e.required and e.answer == "relief" for e in elements),
        needs_review_reason=reason,
        evidence=s.evidence[: len(f.evidence)] if f else [],
        facts=f.facts if f else [],
        steps=s.step,
        tokens_in=s.tokens_in,
        tokens_out=s.tokens_out,
        cost_usd=s.cost,
        proposed_status=f.status if f and status != f.status else None,
        elements=elements,
        review_reasons=[reason]
        if reason and status == "needs_review" and check.elements and check.elements[0].questions
        else [],
    )
    s.route = END


async def finish_questions(
    s: WorkerState,
    deps: WorkerDeps,
    check: Check,
    *,
    verifier: Callable[..., Awaitable[list[EvidenceCheck]]],
    search_complete: bool,
    context_ids: set[str] | None = None,
) -> WorkerResult:
    """One post-submission boundary for A/C and B/LC. Only verified links reach assess."""
    submission = s.questions
    assert submission is not None and s.call is not None
    items = submission.citations()
    model_refs = set(items)
    # An inventory source belongs to its group, independent of model numbering.
    # Recheck the passage under the same pack, user and context as other citations.
    for group, inventory in (deps.inventories or {}).items():
        if inventory.complete and not inventory.objects and inventory.none_basis:
            basis = (deps.inventory_bases or {}).get((group, inventory.none_basis))
            if basis and basis.ok:
                items[f"inventory:{group}"] = EvidenceItem(basis.unit_id, basis.quote, "supports")
    if context_ids is not None:
        items = {k: v for k, v in items.items() if str(v.unit_id) in context_ids}
    checks = await verifier(
        deps.conn,
        user_id=deps.user_id,
        pack_id=deps.pack_id,
        items=list(items.values()),
        timeout_s=deps.tool_timeout_s,
    )
    visible = {
        ref: e
        for ref, e in zip(items, checks, strict=True)
        if e.document_id is not None
        and e.document_id not in deps.excluded_documents
        and e.reason != "unit_not_found"
        and not (context_ids is not None and e.spans_next)
    }
    verified = {ref: e for ref, e in visible.items() if e.ok}
    rejected: dict[Key, dict[str, EvidenceCheck]] = {}
    for key, answer in submission.keyed_answers():
        for number in answer.refs:
            ref = str(number)
            if ref in visible and ref not in verified:
                rejected.setdefault(key, {})[ref] = visible[ref]
    reasons = []
    if s.truncated:
        reasons.append("output_truncated")
    if s.forced:
        reasons.append("cap_hit")
    result = assess(
        check,
        submission.answers(verified),
        search_complete=search_complete,
        inventories=submission.inventories(check, deps.inventories, verified),
        review_reasons=reasons,
    )
    required = {e.id for e in check.elements if e.required}
    elements = [
        ElementResult(
            k.element_id,
            k.element_id in required,
            a.answer,
            a.relief_id,
            a.reason,
            [verified[ref] for ref in a.evidence],
            k.question,
            k.object_id,
            rejected_evidence=list(rejected.get(k, {}).values()),
        )
        for k, a in result.answers.items()
    ]
    linked = {ref for a in result.answers.values() for ref in a.evidence}
    top = [
        e
        for ref, e in verified.items()
        if ref in model_refs and (ref not in linked or e.role != "supports")
    ]
    units = {e.unit_id for ref, e in verified.items() if ref in model_refs}
    names = {spec.name for spec in check.facts}
    pending = list(result.review_reasons)
    s.result = WorkerResult(
        check_id=check.id,
        status=result.status,
        confidence="high" if verified and search_complete and not pending else "low",
        rationale=submission.rationale,
        missing_aspects=[str(k) for k in result.missing],
        relief_applied=any(e.required and e.answer == "relief" for e in elements),
        needs_review_reason=pending[0] if pending else None,
        review_reasons=pending,
        proposed_status=submission.status if submission.status != result.status else None,
        evidence=top,
        elements=elements,
        facts=[f for f in submission.facts if f.name in names and UUID(f.unit_id) in units],
        raw_answers=json.loads(s.call.arguments),
        steps=s.step,
        tokens_in=s.tokens_in,
        tokens_out=s.tokens_out,
        cost_usd=s.cost,
    )
    s.route = END
    return s.result


def _decide(s: WorkerState, check: Check, *, search_complete: bool, parts_covered: bool) -> None:
    """Decide only after every quote has been verified."""
    f = s.submission
    assert f is not None
    status: str = f.status
    high = parts_covered and any(e.ok for e in s.evidence)
    if check.shape == "present":
        required = {e.id for e in check.elements if e.required}
        unmet = [a for a in f.elements if a.id in required and a.answer in {"absent", "unclear"}]
        if unmet and not search_complete:
            for answer in unmet:
                answer.answer = "unclear"
            _finish(s, check, "needs_review", "insufficient_search")
            return
        if status != "inconsistent":
            status = element_status((a.id in required, a.answer) for a in f.elements)
        if any(a.answer == "unclear" for a in unmet):
            high = False
    elif not f.evidence and not search_complete:
        _finish(s, check, "needs_review", "insufficient_search")
        return
    _finish(s, check, status, confidence="high" if high else "low")


def _retry(
    s: WorkerState,
    check: Check,
    message: str,
    *,
    instruction: str = "call submit_finding again",
    detail: str | None = None,
) -> None:
    s.invalid += 1
    s.error_detail = (detail or message)[:1000]
    s.history.append(
        Message(
            "tool" if s.call else "user",
            message[:1000] + "; " + instruction,
            tool_call_id=s.call.id if s.call else None,
        )
    )
    if s.forced:
        _finish(s, check, "needs_review", "cap_hit")
    elif s.invalid >= 2:
        _finish(s, check, "error", "invalid_output")
    else:
        s.route = "guard"


def build_graph(
    deps: WorkerDeps, check: Check, check_set: CheckSet
) -> CompiledStateGraph[GraphState, None, GraphState, GraphState]:
    tools = [ToolSpec(t.name, t.description, t.args_model) for t in tools_for(deps.method)]
    tools.append(submission_tool(check))
    system, user = render(check, check_set.min_searches_for(check.id))

    async def build_prompt(state: GraphState) -> GraphState:
        s = state["worker"]
        if s.step == 0:
            inventory = await run_tool(s.context, "list_documents", {})
            if not inventory.ok:
                raise RuntimeError("Inventory unavailable")
            for document in (inventory.data or {}).get("documents", []):
                for part in document["parts"]:
                    s.parts[part["part_id"]] = part.get("label") or part.get("kind", "Part")
        missing = s.context.coverage.missing_parts(set(s.parts))
        summary = (
            f"State summary: steps left {deps.step_cap - s.step}; "
            f"tokens left {deps.token_cap - s.tokens_in - s.tokens_out}; "
            f"distinct queries {s.context.coverage.distinct_queries} vs min_searches "
            f"{check_set.min_searches_for(check.id)}; unsearched parts: "
            + ", ".join(f"{p}: {s.parts[p]}" for p in sorted(missing))
            + "; candidate unit ids: "
            + ", ".join(s.candidate_units[-20:])
            + "; units already read: "
            + ", ".join(units_already_read(s.history))
        )
        s.messages = [
            Message("system", system),
            Message("user", user),
            # s.history stays complete; only the prompt carries shortened old results.
            *shorten_history(s.history, deps.keep_tool_results),
            Message("user", summary),
        ]
        prompt_tokens = estimate_tokens(s.messages, tools)
        s.forced = (
            s.step >= deps.step_cap - 1
            or prompt_tokens + deps.max_output_tokens > deps.token_cap - s.tokens_in - s.tokens_out
        )
        if s.forced:
            s.messages[-1] = Message("user", summary + "; LAST STEP: call submit_finding now.")
        return state

    async def call_model(state: GraphState) -> GraphState:
        s = state["worker"]
        price = deps.models[deps.model_key]
        estimate = max_cost_usd(
            price,
            prompt_tokens=estimate_tokens(s.messages, tools),
            max_output_tokens=deps.max_output_tokens,
        )
        if not await deps.budget.reserve(estimate):
            _finish(s, check, "not_checked", "budget_exhausted")
            return state
        s.step += 1
        s.call = None
        try:
            response = await deps.llm.complete(
                messages=s.messages,
                tools=tools,
                model_key=deps.model_key,
                seed=deps.seed,
                tool_choice="submit_finding" if s.forced else "required",
                max_output_tokens=deps.max_output_tokens,
            )
        except ToolArgsError as exc:
            await deps.budget.settle(estimate, estimate)
            s.cost += estimate
            _retry(s, check, "Invalid tool arguments", detail=f"Invalid tool arguments: {exc}")
            return state
        except Exception:
            # No usage is available for a failed request; release the reservation.
            await deps.budget.settle(estimate, Decimal(0))
            raise
        actual = cost_usd(price, response.usage)
        await deps.budget.settle(estimate, actual)
        s.cost += actual
        s.tokens_in += response.usage.tokens_in
        s.tokens_out += response.usage.tokens_out
        await record_call(
            deps.conn,
            run_id=deps.run_id,
            check_id=check.id,
            step=s.step,
            response=response,
            cost=actual,
        )
        s.history.append(response.message)
        s.truncated = tools[-1].args_model is SubmitQuestions and response.finish_reason in {
            "max_output_tokens",
            "length",
            "incomplete",
        }
        if s.truncated and (
            len(response.message.tool_calls) != 1
            or response.message.tool_calls[0].name != "submit_finding"
        ):
            _finish(s, check, "needs_review", "output_truncated")
            return state
        if len(response.message.tool_calls) != 1:
            names = ", ".join(c.name[:100] for c in response.message.tool_calls) or "none"
            _retry(
                s,
                check,
                "Expected exactly one tool call",
                detail=f"Expected exactly one tool call, got: {names}",
            )
            return state
        s.call = response.message.tool_calls[0]
        if s.call.name not in {t.name for t in tools}:
            _retry(s, check, "Unknown tool", detail=f"Unknown tool: {s.call.name[:100]}")
        elif s.call.name == "submit_finding":
            s.route = "validate"
        elif s.forced:
            _finish(s, check, "needs_review", "cap_hit")
        else:
            s.route = "run_tool"
        return state

    async def run_tool_node(state: GraphState) -> GraphState:
        s = state["worker"]
        assert s.call is not None
        try:
            args = json.loads(s.call.arguments)
            if not isinstance(args, dict):
                raise TypeError("Expected object")
        except (ValueError, TypeError):
            _retry(
                s,
                check,
                f"Invalid JSON arguments for {s.call.name}",
                instruction="call the tool again with a JSON object.",
            )
            return state
        previous_queries = set(s.context.coverage.queries)
        s.tool_result = await run_tool(s.context, s.call.name, args)
        data = s.tool_result.data or {}
        query = args.get("query")
        scope = set()
        if s.call.name in ("keyword_search", "semantic_search") and isinstance(query, str):
            scope = {
                p
                for tool, q, parts in s.context.coverage.queries - previous_queries
                if tool == s.call.name and q == normalise_query(query)
                for p in parts
            }
        await deps.emit(
            deps.run_id,
            check.id,
            "tool_called",
            {
                "tool": s.call.name,
                "query": normalise_query(query) if isinstance(query, str) else None,
                "part_ids": sorted(scope),
                "category": s.tool_result.category,
                "hits": len(data.get("hits", [])),
                # T32: which units came back, so coverage by result can be measured later.
                "unit_ids": unit_ids_of(data),
                "repeated": "repeated query" in s.tool_result.model_dump_json(),
            },
        )
        s.route = "update_state"
        return state

    def update_state(state: GraphState) -> GraphState:
        s = state["worker"]
        assert s.tool_result is not None and s.call is not None
        s.history.append(Message("tool", s.tool_result.model_dump_json(), tool_call_id=s.call.id))

        def collect(value: Any) -> None:
            if isinstance(value, dict):
                uid = value.get("unit_id")
                if isinstance(uid, str):
                    if uid in s.candidate_units:
                        s.candidate_units.remove(uid)
                    s.candidate_units.append(uid)
                for child in value.values():
                    collect(child)
            elif isinstance(value, list):
                for child in value:
                    collect(child)

        collect(s.tool_result.data)
        return state

    def guard(state: GraphState) -> GraphState:
        s = state["worker"]
        if s.step >= deps.step_cap or s.tokens_in + s.tokens_out >= deps.token_cap:
            _finish(s, check, "needs_review", "cap_hit")
        else:
            s.route = "build_prompt"
        return state

    def validate(state: GraphState) -> GraphState:
        s = state["worker"]
        assert s.call is not None
        try:
            parsed = parse_tool_call(s.call, tools)
            if isinstance(parsed, SubmitQuestions):
                s.questions = parsed
                s.route = "verify"
                return state
            assert isinstance(parsed, SubmitFinding)
            parsed.drop_uncited_facts()
            parsed.check_rules(check)
        except (ToolArgsError, ValueError) as exc:
            if s.truncated:
                _finish(s, check, "needs_review", "output_truncated")
                return state
            _retry(s, check, str(exc), detail=f"submit_finding rejected: {exc}")
            return state
        s.submission = parsed
        s.route = "verify"
        return state

    async def verify(state: GraphState) -> GraphState:
        s = state["worker"]
        if s.questions is not None:
            await finish_questions(
                s,
                deps,
                check,
                verifier=verify_evidence,
                search_complete=accept(
                    s.context.coverage, check_set.min_searches_for(check.id), set(s.parts)
                ),
            )
            return state
        assert s.submission is not None
        s.evidence = await verify_evidence(
            deps.conn,
            user_id=deps.user_id,
            pack_id=deps.pack_id,
            items=s.submission.evidence_items(),
            timeout_s=deps.tool_timeout_s,
        )
        failures = [e for e in s.evidence if not e.ok]
        if failures:
            s.verification_failures += 1
            assert s.call is not None
            s.history.append(
                Message(
                    "tool",
                    json.dumps([{"unit_id": str(e.unit_id), "reason": e.reason} for e in failures])
                    + "; call submit_finding again with corrected quotes",
                    tool_call_id=s.call.id,
                )
            )
            if s.forced:
                _finish(s, check, "needs_review", "cap_hit")
            elif s.verification_failures >= 2:
                _finish(s, check, "needs_review", "quote_verification_failed")
            else:
                s.route = "guard"
        else:
            s.route = "decide"
        return state

    def decide(state: GraphState) -> GraphState:
        s = state["worker"]
        assert s.submission is not None
        if s.forced:
            _finish(s, check, "needs_review", "cap_hit")
        else:
            _decide(
                s,
                check,
                search_complete=accept(
                    s.context.coverage, check_set.min_searches_for(check.id), set(s.parts)
                ),
                parts_covered=not s.context.coverage.missing_parts(set(s.parts)),
            )
        return state

    graph = StateGraph(GraphState)
    graph.add_node("build_prompt", build_prompt)
    graph.add_node("call_model", call_model)
    graph.add_node("run_tool", run_tool_node)
    graph.add_node("update_state", update_state)
    graph.add_node("guard", guard)
    graph.add_node("validate", validate)
    graph.add_node("verify", verify)
    graph.add_node("decide", decide)
    graph.add_edge(START, "build_prompt")
    graph.add_edge("build_prompt", "call_model")

    def route(state: GraphState) -> str:
        return state["worker"].route

    for name in ("call_model", "run_tool", "guard", "validate", "verify"):
        graph.add_conditional_edges(name, route)
    graph.add_edge("update_state", "guard")
    graph.add_edge("decide", END)
    return graph.compile()


async def run_worker(deps: WorkerDeps, check: Check, check_set: CheckSet) -> WorkerResult:
    s = WorkerState(
        ToolContext(
            deps.conn,
            deps.user_id,
            deps.pack_id,
            deps.embedder,
            deps.tool_timeout_s,
            excluded_documents=deps.excluded_documents,
        )
    )
    try:
        await build_graph(deps, check, check_set).ainvoke(
            {"worker": s}, config={"recursion_limit": max(100, deps.step_cap * 8 + 10)}
        )
    except LLMAuthError:
        raise
    except LLMRetryExhausted:
        _finish(s, check, "error", "llm_unavailable")
    except LLMBadRequest:
        _finish(s, check, "error", "llm_rejected")
    except Exception as exc:  # noqa: BLE001 - task requires a safe result for graph errors
        logger.error("Worker exception type: %s", type(exc).__name__)
        _finish(s, check, "error", "internal_error")
    assert s.result is not None
    return s.result
