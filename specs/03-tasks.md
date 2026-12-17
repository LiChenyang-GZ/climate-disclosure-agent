# Task plan

Implementation is split into small tasks. Each task is one module plus its tests, run by Codex in a fresh session (see `AGENTS.md`). The detailed spec for each task (`specs/tasks/TNN.md`, from `_template.md`) is written just before its batch starts, so lessons from earlier batches carry forward. The table at the end lists the libraries and decisions each task must follow, so a spec can be written without re-reading the whole design.

- **Model**: `luna` = gpt-6-luna (cheap), `sol` = gpt-6.1-sol (strong).
- **Tier**: `strict` = reviewed line by line, every failure case must have a test; `normal` = reviewed via summary, diff and CI.
- **Owner**: `codex` writes code; `claude` writes content that needs domain judgement (check definitions, answer keys).

## Phase 1 — backend core and evaluation (before 30 Oct, uses OpenAI credits)

| ID | Task | Depends on | Model | Tier | Owner | Batch |
|---|---|---|---|---|---|---|
| T00 | Repo skeleton: Python package (uv), FastAPI `/health`, one pytest, ruff config. Trial run of the whole Codex → PR → CI loop | — | luna | normal | codex | 0 |
| T01 | Docker Compose: Postgres with pgvector, api and worker containers; Alembic set up | T00 | luna | normal | codex | 1 |
| T02 | Database schema: packs, team membership, documents, units (parent/child), checks, runs, run_events, findings, evidence, facts, inconsistencies, reviews, audit_log | T01 | sol | normal | codex | 1 |
| T03 | `checks.yaml`: the 15 checks (AASB S2 + ASIC 2026 review), evidence criteria, allowed reliefs, facts to extract, min distinct searches. Loader and Pydantic models | T00 | luna (loader) | normal | claude (content) + codex (loader) | 1 |
| T04 | PDF parsing: reading order for two-column pages, header/footer removal, printed vs PDF page numbers, two-page spreads, paragraph units capped at ~350 tokens, section parents; `document_parts` migration and `parts.yaml` loader | T02 | sol | normal | codex | 2 |
| T05 | PDF tables: one child unit per row with header, whole table as parent (Markdown) | T04 | sol | normal | codex | 2 |
| T06 | Indexing: contextual header per unit, Postgres full-text (`ts_rank_cd`), local `bge-small` embeddings into pgvector | T04 | sol | normal | codex | 2 |
| T07 | LLM layer: OpenAI client wrapper, strict function calling + Pydantic validation, retry with backoff, fail fast on 401, token and cost accounting, request fingerprint, fake LLM for tests | T00 | sol | normal | codex | 3 |
| T08 | Agent tools: `list_documents`, `keyword_search`, `read_unit` (child or parent), `semantic_search`; unified result envelope; team-based permission filter in every query | T06 | sol | strict | codex | 3 |
| T09 | Database-level permissions: read-only role for the tool layer, Postgres row-level security by team | T08 | sol | strict | codex | 3 |
| T10 | Quote verifier: verbatim match after whitespace normalisation, adjacent-unit join across pages, permission check on cited units | T08 | sol | strict | codex | 4 |
| T11 | Worker loop (explicit LangGraph nodes, no prebuilt agent): structured state (queries, files covered, candidate evidence, open aspects), step and token caps, repeated-query detection, "no evidence" rule, `submit_finding` | T07, T08, T10 | sol | strict | codex | 4 |
| T12 | Orchestration: outer LangGraph graph, `Send` fan-out with max concurrency 5, budget pre-deduction, Postgres checkpointer, run statuses, human-review interrupt | T11 | sol | strict | codex | 4 |
| T13 | Inconsistency detection: fact normalisation (units, scope, year), code comparison for T3/T4/T6, cross-reference check for T5 | T11 | sol | normal | codex | 5 |
| T14 | Worker process: claim runs with `SKIP LOCKED`, lease and heartbeat, `run_events` + LISTEN/NOTIFY | T12 | sol | normal | codex | 5 |
| T15 | Synthetic company (Wattlebrook Energy): generator for an annual report containing the sustainability report as a page-range part (with `parts.yaml`) + a supplement PDF (D76), with planted issues (T1, T3, T4, T5, disclaimer, single scenario, injection) and difficulty rules; answer key | T03 | sol | normal | codex (generator) + claude (issue spec, answer key review) | 5 |
| T16 | Retrieval method B (classic RAG): hybrid search with RRF, retrieval quality threshold, single model call | T08, T07 | sol | normal | codex | 6 |
| T17 | Method C (agent + semantic tool) and long-context baseline | T11, T16 | luna | normal | codex | 6 |
| T18 | Evaluation harness: answer key format, status accuracy, evidence recall, citation accuracy, process metrics, injection as hard gate, Hit@K / MRR, repeated runs, `report.md` | T15, T17 | sol | normal | codex | 6 |
| T19 | CI: ruff, mypy, pytest, retrieval eval on the synthetic company (no LLM calls) | T18 | sol | normal | codex | 6 |
| T24 | Keyword search matches any query term (OR) and ranks with `ts_rank_cd` (D77); found in the first paid eval | T08, T19 | sol | strict | codex | 6.5 |
| T25 | LLM client on the OpenAI Responses API; no temperature/seed; reasoning effort per model (D78) | T07 | sol | normal | codex | 6.5 |
| T26 | Spreads: decide halves from text only and detect tables per half, so a table across a CBA spread no longer blocks the split (D70); found in T23 | T04, T05 | sol | normal | codex | 7 |
| T20 | REST API: packs, upload, parse, runs, findings, review (optimistic lock), export; demo-user header; idempotency key | T12, T14 | sol | normal | codex | 7 |
| T21 | Langfuse tracing | T11 | sol | normal | codex | 7 |
| T22 | MCP server (Python, stdio): read-only tools + `start_check`, same permission functions | T08, T20 | sol | normal | codex | 7 |
| T23 | Real companies: confirm 4 ASX companies, download list, check text layer, write `parts.yaml` (PDF page ranges), ingest, update ASIC sources in `checks.yaml` to REP 839 after checking the PDF (D73), label evidence and run Christy's 12-cell blind check (D71); scale layer of 20–30 unlabelled reports (D72) | T06 | — | — | claude + Christy | 6–7 |
| E1–E6 | Experiments (see decision cards): run against real and synthetic packs, fill results | T18, T23 | luna / sol | — | claude | by 30 Oct |

## Libraries and decisions per task

Section numbers refer to `02-design.md`; D-numbers to its decision digest (§15).

| ID | Libraries | Design | Decisions |
|---|---|---|---|
| T00 | uv, fastapi, uvicorn, pydantic-settings, pytest, httpx, ruff, mypy | §1, §3 | — |
| T01 | docker compose, `pgvector/pgvector:pg16`, sqlalchemy[asyncio], asyncpg, alembic | §2 | D8, D43 |
| T02 | sqlalchemy, alembic, pgvector (python), testcontainers | §4 | D24, D52, D53, D66 |
| T03 | pyyaml, pydantic | §7, §10 | D36, D38, D58 |
| T04 | pymupdf, pyyaml, alembic | §4, §5 | D5, D31, D32, D34, D49, D52, D69, D70 |
| T05 | pymupdf (`find_tables`) | §5 | D33, D62 |
| T06 | Postgres `tsvector`/`ts_rank_cd`, sentence-transformers (`bge-small-en-v1.5`), pgvector | §5, §6 | D6, D8, D10, D35 |
| T07 | openai, pydantic, tenacity | §1 models, §7, §8 | D18, D20, D21, D22, D27, D46, D47, D48, D66 |
| T08 | sqlalchemy, alembic | §4, §5, §6 | D11, D28, D29, D58, D60, D62, D69, D75 |
| T09 | Postgres roles + RLS policies, testcontainers | §4 | D61 |
| T10 | stdlib only | §7 | D17, D28, D75 |
| T11 | langgraph | §7 | D2, D12, D14, D15, D30, D39, D40, D58, D59, D67, D69 |
| T12 | langgraph, langgraph-checkpoint-postgres | §8 | D1, D3, D16, D22, D23, D45 |
| T13 | stdlib, pydantic | §9 | D41, D42, D74 |
| T14 | asyncpg (LISTEN/NOTIFY) | §2 | D43, D44, D65 |
| T15 | reportlab (PDF generation) | §5, §13 | D55, D64, D68, D69, D71, D76 |
| T16 | pgvector, sentence-transformers | §10 | D7, D36, D37, D63 |
| T17 | openai via `LLMClient` | §10 | D4, D9 |
| T18 | pyyaml | §13 | D26, D48, D54, D55, D64, D70, D71, D72, D74 |
| T19 | GitHub Actions | §13 | D56, D72 |
| T24 | Postgres `plainto_tsquery` / `tsquery` | §1, §6 | D35, D77 |
| T25 | openai (Responses API) | §1, §7 | D46, D66, D78 |
| T26 | pymupdf | §5 | D33, D52, D70 |
| T31 | google-genai | §1, §7 | D46, D78, D89, D90 |
| T35 | pyyaml, pydantic, alembic | §16.1 | D88, D93 |
| T36 | pyyaml, pydantic, alembic | §16.2 | D58, D88, D93, D94 |
| T38 | stdlib, pydantic | §16.3 | D93, D95 |
| T43 | reportlab | §13, §16.4 | D76, D96 |
| T37 | pyyaml, hypothesis | §13, §16.4 | D48, D54, D96 |
| T20 | fastapi, sse-starlette | §11 | D24, D44, D50 |
| T21 | langfuse | §1 | D25 |
| T22 | mcp (Python SDK, stdio) | §12 | D13, D51 |
| T23 | — | §5, §13 | D55, D69, D70, D71, D72, D73 |

## Phase 1b — fixes from the design review (17 Nov 2026, Claude Code, no OpenAI credits)

From note 13 step 4 and the 17 Nov design review: changes that need no design discussion and survive it. One PR each, in order.

| ID | Task | Depends on | Tier | Decisions |
|---|---|---|---|---|
| T27 | Record each run's settings on the run; the stored values are the ones used | T12, T18 | normal | D15, D79, D87 |
| T28 | Keep the model's status as `proposed_status` when code overrides it to needs review | T11, T27 | normal | D12, D30, D58, D88 |
| T29 | Store model responses; replay a recorded run without calling the model | T07, T12, T27 | normal | D46, D66, D89 |
| T30 | Shorten old tool results in the agent's prompt (keep the newest 3) | T11, T27 | strict | D15, D59, D79 |

## Phase 1c — no-cost work while the design discussion waits (27 Nov 2026, Claude Code, no OpenAI credits)

Christy, 27 Nov: do everything that does not need her. The design items (check types, elements, evaluation by evidence location, U4 / U5 / X6) wait for the discussion. One PR each.

| ID | Task | Depends on | Tier | Decisions |
|---|---|---|---|---|
| T31 | Gemini as a second model provider behind `LLMClient` | T07, T25, T29 | normal | D46, D90 |
| T32 | Small fixes: compare keeps `proposed_status`, `run_eval --keep-tool-results`, API runs record settings when queued, tool events name their units | T13, T27, T28, T30 | normal | D87, D88 |
| T33 | Show pages with no readable text (pack, API, exports) | T04, T20, U2 | normal | D92 |
| T34 | Stop a run after 3 checks in a row fail with the model unavailable | T12, T14 | normal | D21, D91 |

## Phase 2 — UI and extras (Claude Code writes the code, no OpenAI credits)

Started 27 Oct 2026. Claude writes code and tests directly on `task/<ID>` branches; same review and merge rules as Phase 1 (`CLAUDE.md` steps 4–7, without Codex). UI decisions: D80–D82.

| ID | Task | Depends on | Tier | PRD | Batch |
|---|---|---|---|---|---|
| U1 | `web/` skeleton (Next.js, TypeScript, Tailwind, Playwright, CI job); top bar with demo-user switch; Packs page (empty / not assigned / loading / error + Retry / rows with latest-run summary); New pack dialog (validation, duplicate, server error). Backend: `GET /me`, `GET /teams`, latest-run summary and team name on `GET /packs`, duplicate company + year → 409 | T20 | normal | 6.1, 6.2; 9.1 #1 | P1 |
| U2 | Pack detail: document list, upload (type guessed from file name, unsupported format, too large, duplicate skipped, 20-file limit, per-file retry), sustainability part page range, Parse with live status, "no sustainability report" banner, delete file; pack status on the list | U1 | normal | 6.3; 9.1 #2, #3 | P1 |
| U3 | New check button (enabled rules, "will be skipped" notice) and dialog (method, model, checks, budget, estimate; one run per click via `Idempotency-Key`; "API key not set"; "already running on this pack") and progress page (SSE through the proxy, per-check rows, reconnect banner with polling fallback, cost / budget bar, Cancel, Error / Stopped: budget / Cancelled / Failed) | U2 | normal | 6.4, 6.5; 9.1 #4, #5 | P2 |
| U4 | Report page: header facts, Draft / Final, fixed disclaimer line, status counts as filters, table, export (md / json / csv), in-progress and failed states | U3 | normal | 6.6; 9.1 #6 | P2 |
| U5 | Finding detail and review: rationale and requirement source, evidence cards, source viewer (unit + neighbours, Open PDF at page), inconsistency side by side, "relief applied", agent trace; review form (note rule, optimistic lock, server error, last review → Final); injection text shown as data | U4 | strict | 6.7; 9.1 #7, #8, #9 | P3 |
| X1 | Docx / xlsx parsing into the same units (paragraphs, table rows) with page = section / sheet locator | T04 | normal | 6.3 | P4 |
| X4 | Claude skill that drives the MCP server (`list_packs` → `start_check` → `get_findings`), with the MCP permission state test (9.1 #10) | T22 | normal | 6.8; 9.1 #10 | P4 |
| X5 | Claude Code hooks for this repo (e.g. block edits to protected paths, run ruff on edited Python) | — | normal | — | P4 |
| X2 | OneDrive / SharePoint import (Microsoft Graph, device-code sign-in); tested against recorded responses, real tenant later (Christy, 27 Oct) | U2 | normal | 6.9 | P5 |
| X3 | Salesforce push of follow-ups as Cases (OAuth, idempotent per finding); tested against recorded responses, real org later (Christy, 27 Oct) | U5 | normal | 6.10 | P5 |
| X6 | README (comparison table from real runs), five screenshots, three-minute video script | all | normal | 9.1, 9.3 | P6 |

Batches: P1 = U1, U2 · P2 = U3, U4 · P3 = U5 · P4 = X1, X4, X5 · P5 = X2, X3 · P6 = X6.

## Phase 3 — check shapes, elements and evaluation v2 (from 17 Dec 2026)

Decided with Christy on 17 Dec (D93–D97, design §16). Codex (`gpt-6.3-astra`, high) writes code and tests; Claude writes specs, the element list, term lists and element-level reference answers, and reviews. Paid runs and Codex only before 20 Dec or on 5–7 Jan.

| ID | Task | Depends on | Tier | Decisions |
|---|---|---|---|---|
| T35 | Check shapes (`present` / `absent` / `every`), precondition, new statuses `no_issue_found`, `issue_found`, `not_applicable`; A1 on the REP 839 literal definition; prompts, finding rules, migration, API / exports / UI labels, answer-key statuses | T28, T32 | strict | D93 |
| T36 | Elements per present-shape check, element answers in `submit_finding` (methods A, B, C, LC), decision table in code, per-element reliefs and preconditions, storage and API / exports / UI; element-level answer-key format | T35 | strict | D94 |
| T38 | Layer 2 (method S) for A1–A3: term lists, full-pack candidate scan, batched classification, A2 pairing, candidate cap and counts; `run_eval` method S | T35 | strict | D95 |
| T43 | Wattlebrook: 3–5 cases per failure mode, G2 ambiguity removed, 2–3 unambiguous absent elements; element-level answer key | T36 | normal | D96 |
| T44 | Shortening keeps `read_unit` text; only old search and inventory results are shortened; summary lists units already read | T30, T32 | strict | D59, D98 |
| T37 | Evaluation v2: element evidence location, false present vs miss, deletion test, failure-mode breakdown, candidate recall, Hypothesis quote invariant, memorisation test, paired comparison | T36, T38, T43 | normal | D96 |

Order: T44 (fix found in the 17 Dec T30 run, in parallel with T35); T35 → (T36 ∥ T38) → T43 → T37. After T37: agent coverage by result location and search totals / page-range search (strict, note 13 items 2, 16, 17), then T39–T42 from the owner's plan.

## Estimated OpenAI spend (Phase 1 coding)

About 16 tasks on `sol` at roughly $1–2 each and 7 on `luna` at under $0.30 each: about **$18–33**. Actual after batch 6 (T17): $9.08 for T00–T17; from T19 on every task uses `sol` (Christy, 26 Oct), since luna was not cheaper on large tasks. The budget is $25, so the estimate will be re-checked after batch 0 using the trial task's real cost, and more tasks will move to `luna` if needed.
