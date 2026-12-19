"""Method S: exhaustive term matching followed by verified, batched classifications."""

import hashlib
import json
import re
from dataclasses import dataclass
from decimal import Decimal
from functools import cache
from itertools import batched, islice
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, StrictBool, ValidationError
from sqlalchemy.ext.asyncio import AsyncConnection

from cda.agent.prompts import _read, prompt_sha256
from cda.agent.state import WorkerResult
from cda.agent.worker_graph import WorkerDeps
from cda.checks.models import Check, CheckSet
from cda.db.models import Document, Unit
from cda.llm.calls import record_call
from cda.llm.client import parse_tool_call
from cda.llm.cost import cost_usd, estimate_tokens, max_cost_usd
from cda.llm.types import (
    LLMAuthError,
    LLMRetryExhausted,
    Message,
    ToolArgsError,
    ToolCall,
    ToolSpec,
)
from cda.tools.context import ToolContext
from cda.tools.parts_sql import inventory, part_kind, unit_query
from cda.tools.rls import tool_scope
from cda.verify.evidence import EvidenceCheck, Role
from cda.verify.quotes import match_quote, normalise


def scan_prompt_sha256(directory: Path | None = None) -> str:
    return hashlib.sha256(
        _read("scan_system.md", directory) + _read("scan_check.md", directory)
    ).hexdigest()


def run_prompt_sha256(method: str, checks: CheckSet | None = None) -> str:
    return scan_prompt_sha256() if method == "S" else prompt_sha256(checks=checks)


@cache
def _pattern(term: str) -> re.Pattern[str]:
    prefix = term.endswith("*")
    stem = normalise(term.removesuffix("*"))
    pattern = re.escape(stem)
    if stem.lower() not in ("www.", "http"):
        if stem[0].isalnum():
            pattern = r"\b" + pattern
        if prefix:
            pattern += r"(?:[^\W\d_]|-)*"
        if stem[-1].isalnum():
            pattern += r"\b"
    return re.compile(pattern, re.IGNORECASE)


def matched_terms(text: str, terms: list[str]) -> list[str]:
    text = normalise(text)
    return [term for term in terms if _pattern(term).search(text)]


@dataclass(frozen=True)
class Candidate:
    unit_id: UUID
    document_id: UUID
    filename: str
    part_kind: str
    pdf_page: int
    text: str
    matched_terms: list[str]
    next_text: str | None = None

    def evidence(self, quote: str | None, role: Role) -> EvidenceCheck:
        if quote is None:
            raise ValueError("Missing evidence quote")
        match = match_quote(quote, self.text, self.next_text)
        if not match.ok and not (
            match.reason == "too_short" and normalise(quote) == normalise(self.text)
        ):
            raise ValueError(f"Invalid quote: {match.reason}")
        return EvidenceCheck(
            self.unit_id, quote, role, True, "ok", match.spans_next, self.pdf_page, self.document_id
        )


async def _load_pack(ctx: ToolContext) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]]]:
    stmt = (
        unit_query(ctx)
        .with_only_columns(
            Unit.id, Unit.document_id, Document.filename, part_kind, Unit.pdf_page, Unit.text
        )
        .where(Unit.kind.in_(("paragraph", "table_row")))
        .order_by(Document.filename, Document.id, Unit.seq)
    )
    async with tool_scope(ctx.conn, ctx.user_id, ctx.timeout_s):
        docs = await inventory(ctx)
        rows = (await ctx.conn.execute(stmt)).mappings()
        return docs, [dict(row) for row in rows]


Hazard = Literal["flood", "bushfire", "storm", "cyclone", "hail", "drought", "heat", "other"]
_HAZARD_TERMS = {
    "flood": {
        "flood*",
        "inundation",
        "sea level",
        "sea-level",
        "rainfall",
        "riverine",
        "coastal",
        "storm surge",
    },
    "bushfire": {"bushfire*", "wildfire*", "fire weather", "fire season*", "fire danger"},
    "storm": {"storm*", "wind*", "east coast low", "severe weather"},
    "cyclone": {"cyclone*", "tropical", "typhoon*", "hurricane*"},
    "hail": {"hail*"},
    "drought": {"drought*", "water scarcity", "water stress", "rainfall"},
    "heat": {"heatwave*", "heat", "extreme heat", "temperature*"},
}
_HAZARD_TERMS["other"] = {"physical risk*", "acute", "chronic", "extreme weather"}.union(
    *_HAZARD_TERMS.values()
)
# Match the union once per sustainability unit, before the effects are classified.
_RISK_TERMS = sorted(_HAZARD_TERMS["other"])


def _partition(rows: list[dict[str, Any]], check: Check) -> tuple[list[Candidate], list[Candidate]]:
    candidates: list[Candidate] = []
    risks: list[Candidate] = []
    for index, row in enumerate(rows):
        sustainability = row["part_kind"] == "sustainability"
        if check.id == "A3" and not sustainability:
            continue
        risk_side = check.id == "A2" and sustainability
        terms = matched_terms(row["text"], _RISK_TERMS if risk_side else check.terms)
        if terms:
            # The successor in reading order need not itself match any term.
            following = rows[index + 1] if index + 1 < len(rows) else None
            next_text = (
                following["text"]
                if following and following["document_id"] == row["document_id"]
                else None
            )
            target = risks if risk_side else candidates
            target.append(
                Candidate(
                    row["id"],
                    row["document_id"],
                    row["filename"],
                    row["part_kind"],
                    row["pdf_page"],
                    row["text"],
                    terms,
                    next_text,
                )
            )
    return candidates, risks


async def scan_candidates(
    conn: AsyncConnection,
    user: UUID,
    pack: UUID,
    check: Check,
    *,
    excluded_documents: frozenset[UUID] = frozenset(),
) -> list[Candidate]:
    """Return all visible candidates before the classification cap, excluding A2 risk units."""
    _, rows = await _load_pack(ToolContext(conn, user, pack, excluded_documents=excluded_documents))
    return _partition(rows, check)[0]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Answer(_Strict):
    unit_id: str
    quote: str | None = None
    reason: str


class _Disclaimer(_Answer):
    label: Literal[
        "not_a_disclaimer",
        "out_of_scope",
        "acceptable",
        "issue_do_not_rely",
        "issue_no_responsibility",
    ]


class _Effect(_Answer):
    label: Literal["not_weather_effect", "weather_effect"]
    hazards: list[Hazard] | None = None


class _Reference(_Answer):
    label: Literal[
        "not_cross_reference",
        "cross_reference_ok",
        "issue_no_location",
        "issue_third_party",
        "issue_not_in_pack_or_not_entity",
    ]


_Classification = _Disclaimer | _Effect | _Reference


class _Batch[T](_Strict):
    classifications: list[T]


class _Risk(_Strict):
    hazard: Hazard
    matched: StrictBool
    unit_id: str | None
    quote: str | None


_SCHEMAS: dict[str, tuple[type[BaseModel], type[_Classification]]] = {
    "A1": (_Batch[_Disclaimer], _Disclaimer),
    "A2": (_Batch[_Effect], _Effect),
    "A3": (_Batch[_Reference], _Reference),
}
_RISK_TOOL = ToolSpec(
    "match_physical_risk", "Match the requested climate-related physical risk.", _Risk
)


class _StopScan(Exception):
    """A terminal finding reason."""


def _evidence(unit: Candidate, answer: _Classification) -> EvidenceCheck | None:
    if isinstance(answer, _Effect) and (answer.label == "weather_effect") != bool(answer.hazards):
        raise ValueError("List the hazards only for each weather_effect")
    if answer.label in (
        "not_a_disclaimer",
        "out_of_scope",
        "not_weather_effect",
        "not_cross_reference",
    ):
        return None
    return unit.evidence(answer.quote, "side_a" if isinstance(answer, _Effect) else "supports")


_Validated = tuple[_Classification, EvidenceCheck | None]


def _validate_batch(
    output: _Batch[object], units: tuple[Candidate, ...], model: type[_Classification]
) -> tuple[dict[UUID, _Validated], list[str]]:
    by_id: dict[str, list[object]] = {}
    for item in output.classifications:
        if isinstance(item, dict) and isinstance(item.get("unit_id"), str):
            by_id.setdefault(item["unit_id"], []).append(item)
    valid: dict[UUID, _Validated] = {}
    errors = []
    for unit in units:
        items = by_id.get(str(unit.unit_id), [])
        if len(items) != 1:
            errors.append(f"{'Duplicate' if items else 'Missing'} unit_id {unit.unit_id}")
            continue
        try:
            answer = model.model_validate(items[0])
            valid[unit.unit_id] = answer, _evidence(unit, answer)
        except ValidationError as exc:
            error = exc.errors(include_input=False)[0]
            errors.append(f"{unit.unit_id}: {error['loc']} {error['type']}")
        except ValueError as exc:
            errors.append(f"{unit.unit_id}: {exc}")
    return valid, errors


class _Scanner:
    def __init__(self, deps: WorkerDeps, check: Check, filenames: list[str]) -> None:
        self.deps = deps
        self.check = check
        self.filenames = filenames
        self.result = WorkerResult(
            check.id, "no_issue_found", None, "", [], False, None, [], [], 0, 0, 0, Decimal(0)
        )
        self.batches = 0
        self.retries = 0
        self.classified = 0
        self.unclassified = 0

    def messages(self, units: tuple[Candidate, ...], task: str) -> list[Message]:
        # One JSON object per line keeps quoted text separate from the numbering.
        lines = []
        for index, unit in enumerate(units, 1):
            data = {
                "unit_id": str(unit.unit_id),
                "filename": unit.filename,
                "part_kind": unit.part_kind,
                "pdf_page": unit.pdf_page,
                "text": unit.text,
            }
            lines.append(f"{index}. {json.dumps(data, ensure_ascii=False)}")
        prompt = (
            _read("scan_check.md")
            .decode()
            .format(
                id=self.check.id,
                title=self.check.title,
                requirement=self.check.requirement,
                filenames=json.dumps(self.filenames, ensure_ascii=False),
                task=task,
                batch="\n".join(lines),
            )
        )
        return [Message("system", _read("scan_system.md").decode()), Message("user", prompt)]

    async def call(self, messages: list[Message], tool: ToolSpec) -> ToolCall:
        deps, result = self.deps, self.result
        price = deps.models[deps.model_key]
        estimate = max_cost_usd(
            price,
            prompt_tokens=estimate_tokens(messages, [tool]),
            max_output_tokens=deps.max_output_tokens,
        )
        if not await deps.budget.reserve(estimate):
            raise _StopScan("budget_exhausted")
        result.steps += 1
        try:
            response = await deps.llm.complete(
                messages=messages,
                tools=[tool],
                model_key=deps.model_key,
                seed=deps.seed,
                tool_choice=tool.name,
                max_output_tokens=deps.max_output_tokens,
            )
        except ToolArgsError:
            result.cost_usd += estimate
            await deps.budget.settle(estimate, estimate)
            raise
        except LLMAuthError:
            await deps.budget.settle(estimate, Decimal(0))
            raise
        except LLMRetryExhausted as exc:
            await deps.budget.settle(estimate, Decimal(0))
            raise _StopScan("llm_unavailable") from exc
        except Exception as exc:
            await deps.budget.settle(estimate, Decimal(0))
            raise _StopScan("invalid_output") from exc
        cost = cost_usd(price, response.usage)
        await deps.budget.settle(estimate, cost)
        result.cost_usd += cost
        result.tokens_in += response.usage.tokens_in
        result.tokens_out += response.usage.tokens_out
        await record_call(
            deps.conn,
            run_id=deps.run_id,
            check_id=self.check.id,
            step=result.steps,
            response=response,
            cost=cost,
        )
        calls = response.message.tool_calls
        if len(calls) != 1 or calls[0].name != tool.name:
            raise ValueError(f"Expected one {tool.name} call")
        return calls[0]

    async def classify(self, units: tuple[Candidate, ...]) -> list[_Validated]:
        self.batches += 1
        schema, model = _SCHEMAS[self.check.id]
        tool = ToolSpec("classify_candidates", "Classify every candidate exactly once.", schema)
        valid: dict[UUID, _Validated] = {}
        pending = units
        errors: list[str] = []
        unusable = 0
        for attempt in range(2):
            messages = self.messages(pending, tool.name)
            if attempt:
                self.retries += 1
                messages.append(Message("user", "Validation error: " + "; ".join(errors)))
            try:
                call = await self.call(messages, tool)
                # Keep the provider schema strict, but parse each returned item independently.
                output = _Batch[object].model_validate_json(call.arguments)
            except (ToolArgsError, ValueError) as exc:
                unusable += 1
                if unusable == 2:
                    self.unclassified += len(pending)
                    raise _StopScan("invalid_output") from exc
                errors = [f"Expected one {tool.name} call with a classifications array."]
                continue
            answers, errors = _validate_batch(output, pending, model)
            valid.update(answers)
            self.classified += len(answers)
            pending = tuple(u for u in pending if u.unit_id not in valid)
            if not pending:
                break
        self.unclassified += len(pending)
        return [valid[u.unit_id] for u in units if u.unit_id in valid]

    async def match_risk(
        self, hazard: Hazard, units: tuple[Candidate, ...]
    ) -> EvidenceCheck | None:
        messages = self.messages(units, f"match_physical_risk for {hazard}")
        for attempt in range(2):
            try:
                output = parse_tool_call(await self.call(messages, _RISK_TOOL), [_RISK_TOOL])
                assert isinstance(output, _Risk)
                if output.hazard != hazard:
                    raise ValueError("Different hazard")
                if not output.matched and output.unit_id is None and output.quote is None:
                    return None
                unit = next((u for u in units if str(u.unit_id) == output.unit_id), None)
                if not output.matched or unit is None or output.quote is None:
                    raise ValueError("Invalid risk evidence")
                return unit.evidence(output.quote, "side_b")
            except (ToolArgsError, ValueError) as exc:
                # One retry, like classification batches (18 Dec real run: a quote that did not
                # verify ended QBE A2 as an error).
                if attempt:
                    raise _StopScan("invalid_output") from exc
                self.retries += 1
                messages = [*messages, Message("user", f"Validation error: {exc}")]
        raise AssertionError("unreachable")

    async def assess_effects(
        self, effects: dict[Hazard, EvidenceCheck], risks: list[Candidate]
    ) -> None:
        result = self.result
        if not effects:
            result.status = "not_applicable"
            result.rationale = (
                f"{self.classified} candidates checked, none was a weather-related financial effect"
            )
            return
        pairs: list[EvidenceCheck] = []
        for hazard, effect in effects.items():
            terms = _HAZARD_TERMS[hazard]
            eligible = (u for u in risks if not terms.isdisjoint(u.matched_terms))
            units = tuple(islice(eligible, 30))
            match = await self.match_risk(hazard, units) if units else None
            if match is None:
                result.status = "issue_found"
                result.missing_aspects.append(
                    f"No matching physical risk for {hazard}"
                    if units
                    else f"No sustainability text names the {hazard} hazard"
                )
                result.evidence.append(effect)
            elif len(pairs) < 10:
                pairs.extend([effect, match])
        if not result.missing_aspects:
            result.evidence = pairs

    async def assess(
        self, candidates: list[Candidate], risks: list[Candidate], batch_size: int
    ) -> None:
        effects: dict[Hazard, EvidenceCheck] = {}
        issues = []
        acceptable = []
        result = self.result
        for units in batched(candidates, batch_size):
            for answer, evidence in await self.classify(units):
                if evidence is None:
                    continue
                if isinstance(answer, _Effect):
                    # One effect may name several hazards (wildfire, hurricane and floods).
                    for hazard in dict.fromkeys(answer.hazards or []):
                        effects.setdefault(hazard, evidence)
                elif answer.label.startswith("issue_"):
                    issues.append(evidence)
                    if answer.label not in result.missing_aspects:
                        result.missing_aspects.append(answer.label)
                elif answer.label in ("acceptable", "cross_reference_ok"):
                    acceptable.append(evidence)
        if self.check.id == "A2":
            await self.assess_effects(effects, risks)
        elif issues:
            result.status = "issue_found"
            result.evidence = issues[:10] if self.check.id == "A1" else issues
        else:
            result.evidence = acceptable[:10]


async def run_scan(
    deps: WorkerDeps, check: Check, *, scan_cap: int = 400, scan_batch: int = 20
) -> WorkerResult:
    if check.shape == "present" or check.id not in _SCHEMAS:
        raise ValueError("method_not_supported")
    ctx = ToolContext(
        deps.conn,
        deps.user_id,
        deps.pack_id,
        timeout_s=deps.tool_timeout_s,
        excluded_documents=deps.excluded_documents,
    )
    docs, rows = await _load_pack(ctx)
    parts = {p["part_id"] for d in docs or [] for p in d["parts"]}
    candidates, risks = _partition(rows, check)
    scanner = _Scanner(deps, check, [d["filename"] for d in docs or []])
    result = scanner.result
    capped = len(candidates) > scan_cap
    try:
        if docs is None:
            raise _StopScan("retrieval_forbidden")
        ctx.coverage.record("scan", check.id, parts)
        await scanner.assess(candidates[:scan_cap], risks, scan_batch)
    except _StopScan as exc:
        result.needs_review_reason = str(exc)
        result.status = "not_checked" if str(exc) == "budget_exhausted" else "error"
        result.evidence = []
        result.missing_aspects = []
        result.rationale = str(exc)
    else:
        incomplete = capped or scanner.unclassified > 0
        result.confidence = "low" if incomplete else "high"
        if incomplete and result.status in ("no_issue_found", "not_applicable"):
            result.proposed_status = result.status
            result.status = "needs_review"
            result.needs_review_reason = (
                "unclassified_candidates" if scanner.unclassified else "candidate_cap"
            )
    prefix = (
        f"Scanned {len(parts)} parts: {len(candidates)} candidates found, "
        f"{scanner.classified} classified, {scanner.unclassified} unclassified."
    )
    if capped:
        prefix += f" Candidate cap of {scan_cap} reached."
    result.rationale = f"{prefix} {result.rationale}".rstrip()
    await deps.emit(
        deps.run_id,
        check.id,
        "scan_finished",
        {
            "check_id": check.id,
            "candidates": len(candidates),
            "classified": scanner.classified,
            "unclassified": scanner.unclassified,
            "capped": capped,
            "batches": scanner.batches,
            "retries": scanner.retries,
        },
    )
    return result
