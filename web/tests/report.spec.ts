import { readFile } from "node:fs/promises";

import { expect, test, type Page } from "@playwright/test";

import { CHECKS, mockApi, packDetail, runDetail, type Handler } from "./mock-api";

const DISCLAIMER =
  "Climate Disclosure Agent locates evidence to support review. 'No evidence found' is not a compliance conclusion.";

const SOURCES: Record<string, string> = {
  A1: "ASIC 2026 early observations and REP 839",
  A2: "ASIC 2026 early observations and REP 839",
  A3: "ASIC RG 280",
  A4: "ASIC 2026 early observations and REP 839",
};

type Spec = {
  status: string;
  proposed?: string;
  relief?: boolean;
  evidence?: number;
  reviewed?: boolean;
  reason?: string;
};

/** GET /runs/{id}/findings with the U4 columns; checks not in `done` are Not checked. */
function reportRows(done: Record<string, Spec | string> = {}) {
  return CHECKS.map((c) => {
    const raw = done[c.id];
    const spec: Spec | undefined = typeof raw === "string" ? { status: raw } : raw;
    return {
      id: spec ? `f-${c.id}` : null,
      check_id: c.id,
      title: c.title,
      source: SOURCES[c.id] ?? "AASB S2",
      status: spec?.status ?? "not_checked",
      needs_review_reason: spec?.reason ?? null,
      proposed_status: spec?.proposed ?? null,
      relief_applied: spec?.relief ?? false,
      evidence_count: spec?.evidence ?? (spec ? 2 : 0),
      review_state: spec?.reviewed ? "reviewed" : "none",
    };
  });
}

/** A typical finished run: 12 found, 2 partial, 1 needs review (not reviewed yet). */
const DONE: Record<string, Spec | string> = {
  ...Object.fromEntries(CHECKS.map((c) => [c.id, "evidence_found"])),
  M1: { status: "evidence_found", relief: true, evidence: 3 },
  S4: "partial_evidence",
  A3: "partial_evidence",
  S5: { status: "needs_review", proposed: "partial_evidence", reason: "cap_hit", evidence: 1 },
};

const FINISHED = runDetail({
  status: "waiting_review",
  check_set_version: "2026.10.2",
  model: "gpt-6-luna",
  created_by_handle: "sarah",
  created_by_name: "Sarah Chen",
  spent_usd: "0.284000",
  tokens_in: 120000,
  tokens_out: 4567,
  started_at: "2026-12-11T01:00:00Z",
  finished_at: "2026-12-11T01:02:05Z",
});

const SF_NONE: Handler = () => ({ json: { ready: false, reason: "not_configured", findings: [] } });

async function openReport(page: Page, handlers: Record<string, Handler>) {
  const calls = await mockApi(page, {
    "GET /packs/pack-1": () => ({ json: packDetail() }),
    "GET /runs/run-1/salesforce/cases": SF_NONE,
    ...handlers,
  });
  await page.goto("/runs/run-1/report");
  await expect(page.getByRole("heading", { name: "Report" })).toBeVisible();
  return calls;
}

function row(page: Page, checkId: string) {
  return page.getByTestId("report-row").filter({ hasText: new RegExp(`^${checkId}`) });
}

test.describe("Report page (PRD 6.6, 9.1 #6)", () => {
  test("Draft: header facts, fixed line and one row per check", async ({ page }) => {
    await openReport(page, {
      "GET /runs/run-1": () => ({ json: FINISHED }),
      "GET /runs/run-1/findings": () => ({ json: reportRows(DONE) }),
    });
    await expect(page.getByTestId("report-status")).toHaveText("Draft (1 item awaiting review)");
    await expect(page.getByTestId("disclaimer")).toHaveText(DISCLAIMER);
    await expect(page.getByTestId("report-company")).toContainText("Wattlebrook Energy · FY2026");
    const facts = page.locator("dl");
    await expect(facts).toContainText("2026.10.2");
    await expect(facts).toContainText("Agentic search");
    await expect(facts).toContainText("luna (gpt-6-luna)");
    await expect(facts).toContainText("Sarah Chen");
    await expect(facts).toContainText("2:05");
    await expect(facts).toContainText("124,567");
    await expect(page.getByTestId("report-cost")).toHaveText("$0.28");

    await expect(page.getByTestId("report-row")).toHaveCount(15);
    await expect(row(page, "G1")).toContainText("AASB S2");
    await expect(row(page, "A1")).toContainText("ASIC");
    await expect(row(page, "M1")).toContainText("Relief applied");
    await expect(row(page, "M1").locator("td").nth(4)).toHaveText("3");
    await expect(row(page, "S5")).toContainText("Needs review");
    await expect(row(page, "S5")).toContainText("model: Partial evidence");
    await expect(row(page, "S5")).toContainText("Awaiting review");
    await expect(row(page, "G1").locator("td").nth(5)).toHaveText("—");
  });

  test("Final once every needs-review item is reviewed", async ({ page }) => {
    await openReport(page, {
      "GET /runs/run-1": () => ({ json: { ...FINISHED, status: "final" } }),
      "GET /runs/run-1/findings": () => ({
        json: reportRows({ ...DONE, S5: { status: "needs_review", reviewed: true } }),
      }),
    });
    await expect(page.getByTestId("report-status")).toHaveText("Final");
    await expect(page.getByTestId("disclaimer")).toHaveText(DISCLAIMER);
    await expect(row(page, "S5")).toContainText("Reviewed");
  });

  test("status chips filter the table; unknown statuses still get a label", async ({ page }) => {
    await openReport(page, {
      "GET /runs/run-1": () => ({ json: FINISHED }),
      "GET /runs/run-1/findings": () => ({ json: reportRows({ ...DONE, A1: "issue_found" }) }),
    });
    const partial = page.getByRole("button", { name: "Partial evidence 2" });
    await partial.click();
    await expect(partial).toHaveAttribute("aria-pressed", "true");
    await expect(page.getByTestId("report-row")).toHaveCount(2);
    await expect(row(page, "S4")).toBeVisible();
    await partial.click();
    await expect(page.getByTestId("report-row")).toHaveCount(15);

    await page.getByRole("button", { name: "Issue found 1" }).click();
    await expect(page.getByTestId("report-row")).toHaveCount(1);
    await expect(row(page, "A1")).toContainText("Issue found");
    await page.getByRole("button", { name: "All 15" }).click();
    await expect(page.getByTestId("report-row")).toHaveCount(15);
  });

  test("subset run lists only its checks; only rows with a finding link to the detail", async ({
    page,
  }) => {
    await openReport(page, {
      "GET /runs/run-1": () => ({ json: { ...FINISHED, check_ids: ["G1", "S1"] } }),
      "GET /runs/run-1/findings": () => ({ json: reportRows({ G1: "evidence_found" }) }),
    });
    await expect(page.getByTestId("report-row")).toHaveCount(2);
    await expect(row(page, "G1").getByRole("link", { name: "G1" })).toHaveAttribute(
      "href",
      "/findings/f-G1",
    );
    await expect(row(page, "S1")).toContainText("Not checked");
    await expect(row(page, "S1").getByRole("link")).toHaveCount(0);
  });

  test("in progress: banner with a link back and rows refreshed until it ends", async ({ page }) => {
    let polls = 0;
    await page.clock.install();
    await openReport(page, {
      "GET /runs/run-1": () => {
        polls += 1;
        return {
          json: polls > 1 ? { ...FINISHED, status: "final" } : { ...FINISHED, status: "running", finished_at: null },
        };
      },
      "GET /runs/run-1/findings": () => ({
        json: reportRows(polls > 1 ? { ...DONE, S5: { status: "needs_review", reviewed: true } } : { G1: "evidence_found" }),
      }),
    });
    await expect(page.getByText("Check in progress.")).toBeVisible();
    await expect(page.getByRole("link", { name: "Follow the progress" })).toHaveAttribute(
      "href",
      "/runs/run-1",
    );
    await expect(row(page, "G1")).toContainText("Evidence found");
    await expect(row(page, "G2")).toContainText("Not checked");
    await page.clock.runFor(5_000);
    await expect(page.getByTestId("report-status")).toHaveText("Final");
    await expect(page.getByText("Check in progress.")).toHaveCount(0);
    await expect(row(page, "G2")).toContainText("Evidence found");
  });

  test("failed: reason and Start a new check; no table and no export", async ({ page }) => {
    await openReport(page, {
      "GET /runs/run-1": () => ({
        json: {
          ...FINISHED,
          status: "failed",
          error: "llm_unavailable",
          error_message: "The model service was unavailable for 3 checks in a row.",
        },
      }),
      "GET /runs/run-1/findings": () => ({ json: reportRows() }),
    });
    await expect(page.getByText("The model service was unavailable for 3 checks in a row.")).toBeVisible();
    await expect(page.getByText("This check failed.")).toBeVisible();
    await expect(page.getByRole("link", { name: "Start a new check" })).toHaveAttribute("href", "/packs/pack-1");
    await expect(page.getByTestId("report-row")).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Export" })).toHaveCount(0);
  });

  test("cancelled run says unfinished checks are Not checked", async ({ page }) => {
    await openReport(page, {
      "GET /runs/run-1": () => ({ json: { ...FINISHED, status: "cancelled" } }),
      "GET /runs/run-1/findings": () => ({ json: reportRows({ G1: "evidence_found" }) }),
    });
    await expect(page.getByText("This check was cancelled. Unfinished checks are marked Not checked.")).toBeVisible();
  });

  for (const [label, format, body] of [
    ["Markdown", "md", "DRAFT · 1 item awaiting review\n\n# Climate disclosure evidence report"],
    ["JSON", "json", '{"header":{"notice":"DRAFT · 1 item awaiting review"}}'],
    ["CSV", "csv", "field,value\nnotice,DRAFT · 1 item awaiting review\n"],
  ] as const) {
    test(`Export ${label} downloads report.${format}`, async ({ page }) => {
      await openReport(page, {
        "GET /runs/run-1": () => ({ json: FINISHED }),
        "GET /runs/run-1/findings": () => ({ json: reportRows(DONE) }),
        "GET /runs/run-1/export": (_u, route) => {
          expect(new URL(route.request().url()).searchParams.get("format")).toBe(format);
          return { body, contentType: "application/octet-stream" };
        },
      });
      await page.getByRole("button", { name: "Export" }).click();
      const download = page.waitForEvent("download");
      await page.getByRole("menuitem", { name: label }).click();
      const file = await download;
      expect(file.suggestedFilename()).toBe(`report.${format}`);
      expect(await readFile(await file.path(), "utf-8")).toBe(body);
    });
  }

  test("export failure: message, table unchanged", async ({ page }) => {
    await openReport(page, {
      "GET /runs/run-1": () => ({ json: FINISHED }),
      "GET /runs/run-1/findings": () => ({ json: reportRows(DONE) }),
      "GET /runs/run-1/export": () => ({ status: 500, json: { error: "internal_error", message: "boom" } }),
    });
    await page.getByRole("button", { name: "Export" }).click();
    await page.getByRole("menuitem", { name: "CSV" }).click();
    await expect(page.getByRole("alert").filter({ hasText: "Export failed. Try again." })).toBeVisible();
    await expect(page.getByTestId("report-row")).toHaveCount(15);
  });

  test("alex outside the team is sent to Packs", async ({ page, context }) => {
    await context.addCookies([{ name: "cda_user", value: "alex", url: `http://127.0.0.1:${process.env.PW_PORT ?? 3100}` }]);
    await mockApi(page, {
      "GET /runs/run-1": () => ({ status: 404, json: { error: "not_found", message: "Resource not found" } }),
      "GET /runs/run-1/findings": () => ({ status: 404, json: { error: "not_found", message: "Resource not found" } }),
      "GET /packs": () => ({ json: [] }),
      "GET /teams": () => ({ json: [] }),
    });
    await page.goto("/runs/run-1/report");
    await expect(page).toHaveURL(/\/$/);
    await expect(page.getByText("You don't have access to that page as alex.")).toBeVisible();
  });
});

/** Eligible findings for Salesforce (D85): S4 and A3 are partial. */
function cases(withCase: Record<string, string> = {}) {
  return ["S4", "A3"].map((id) => ({
    finding_id: `f-${id}`,
    check_id: id,
    status: "partial_evidence",
    case_id: withCase[id] ? `500${id}` : null,
    case_number: withCase[id] ?? null,
    case_url: withCase[id] ? `https://example.my.salesforce.com/lightning/r/Case/500${id}/view` : null,
  }));
}

const LINKED = () => ({
  json: packDetail({ salesforce_account: { id: "001A", name: "Wattlebrook Energy Pty Ltd" } }),
});

test.describe("Send to Salesforce (PRD 6.10)", () => {
  const base = {
    "GET /runs/run-1": (() => ({ json: FINISHED })) as Handler,
    "GET /runs/run-1/findings": (() => ({ json: reportRows(DONE) })) as Handler,
    "GET /packs/pack-1": LINKED as Handler,
  };

  for (const [reason, findings, tooltip] of [
    ["not_configured", [], "Connect Salesforce in Settings first"],
    ["not_linked", cases(), "Link this pack to a Salesforce account first"],
    ["nothing_to_send", [], "No findings need a case"],
    ["nothing_to_send", cases({ S4: "00001001", A3: "00001002" }), "Every follow-up already has a case"],
  ] as const) {
    test(`disabled: ${tooltip}`, async ({ page }) => {
      await openReport(page, {
        ...base,
        "GET /runs/run-1/salesforce/cases": () => ({ json: { ready: false, reason, findings } }),
      });
      await expect(page.getByRole("button", { name: "Send to Salesforce" })).toBeDisabled();
      await expect(page.getByTestId("salesforce-send-wrap")).toHaveAttribute("title", tooltip);
    });
  }

  test("confirm, create two cases, numbers shown with links", async ({ page }) => {
    let created = false;
    const calls = await openReport(page, {
      ...base,
      "GET /runs/run-1/salesforce/cases": () => ({
        json: created
          ? { ready: false, reason: "nothing_to_send", findings: cases({ S4: "00001001", A3: "00001002" }) }
          : { ready: true, reason: null, findings: cases() },
      }),
      "POST /runs/run-1/salesforce/cases": () => {
        created = true;
        return {
          json: {
            results: cases({ S4: "00001001", A3: "00001002" }).map((c) => ({ ...c, result: "created", error: null })),
          },
        };
      },
    });
    await page.getByRole("button", { name: "Send to Salesforce" }).click();
    await expect(page.getByRole("alertdialog")).toHaveText(/Create 2 cases on Wattlebrook Energy Pty Ltd\?/);
    await page.getByRole("button", { name: "Create cases" }).click();
    await expect(row(page, "S4").getByRole("link", { name: "00001001" })).toHaveAttribute(
      "href",
      /Case\/500S4/,
    );
    await expect(row(page, "A3")).toContainText("00001002");
    expect(calls.filter((c) => c === "POST /runs/run-1/salesforce/cases")).toHaveLength(1);
  });

  test("one case fails: Failed to create case + Retry creates only that one", async ({ page }) => {
    let posts = 0;
    await openReport(page, {
      ...base,
      "GET /runs/run-1/salesforce/cases": () => ({
        json:
          posts === 0
            ? { ready: true, reason: null, findings: cases() }
            : posts === 1
              ? { ready: true, reason: null, findings: cases({ S4: "00001001" }) }
              : { ready: false, reason: "nothing_to_send", findings: cases({ S4: "00001001", A3: "00001002" }) },
      }),
      "POST /runs/run-1/salesforce/cases": () => {
        posts += 1;
        const [s4, a3] = cases(posts === 1 ? { S4: "00001001" } : { S4: "00001001", A3: "00001002" });
        return {
          json: {
            results:
              posts === 1
                ? [
                    { ...s4, result: "created", error: null },
                    { ...a3, result: "failed", error: { code: "FIELD_INTEGRITY_EXCEPTION", message: "Bad field" } },
                  ]
                : [
                    { ...s4, result: "exists", error: null },
                    { ...a3, result: "created", error: null },
                  ],
          },
        };
      },
    });
    await page.getByRole("button", { name: "Send to Salesforce" }).click();
    await page.getByRole("button", { name: "Create cases" }).click();
    await expect(row(page, "A3")).toContainText("Failed to create case");
    await expect(row(page, "S4")).toContainText("00001001");
    await row(page, "A3").getByRole("button", { name: "Retry" }).click();
    await expect(row(page, "A3")).toContainText("00001002");
    expect(posts).toBe(2);
  });

  test("API limit reached", async ({ page }) => {
    await openReport(page, {
      ...base,
      "GET /runs/run-1/salesforce/cases": () => ({ json: { ready: true, reason: null, findings: cases() } }),
      "POST /runs/run-1/salesforce/cases": () => ({
        status: 503,
        json: {
          error: "salesforce_limit",
          message: "Salesforce API limit reached. Try again later.",
          results: cases().map((c) => ({ ...c, result: "failed", error: { code: "salesforce_limit", message: "limit" } })),
        },
      }),
    });
    await page.getByRole("button", { name: "Send to Salesforce" }).click();
    await page.getByRole("button", { name: "Create cases" }).click();
    await expect(page.getByRole("alert").filter({ hasText: "Salesforce API limit reached. Try again later." })).toBeVisible();
    await expect(row(page, "S4")).toContainText("Failed to create case");
  });

  test("alex sees no Send to Salesforce button", async ({ page, context }) => {
    await context.addCookies([{ name: "cda_user", value: "alex", url: `http://127.0.0.1:${process.env.PW_PORT ?? 3100}` }]);
    await openReport(page, {
      ...base,
      "GET /runs/run-1/salesforce/cases": () => ({ json: { ready: true, reason: null, findings: cases() } }),
    });
    await expect(page.getByTestId("report-row")).toHaveCount(15);
    await expect(page.getByRole("button", { name: "Send to Salesforce" })).toHaveCount(0);
  });
});

test.describe("Finding placeholder (until U5)", () => {
  test("links back to its report", async ({ page }) => {
    await mockApi(page, {
      "GET /findings/f-G1": () => ({ json: { id: "f-G1", run_id: "run-1", check_id: "G1", status: "evidence_found" } }),
    });
    await page.goto("/findings/f-G1");
    await expect(page.getByRole("heading", { name: "G1 · Evidence found" })).toBeVisible();
    await expect(page.getByRole("table")).toHaveCount(0);
    await expect(page.getByRole("link", { name: "Back to the report" })).toHaveAttribute("href", "/runs/run-1/report");
  });
});


test("issue check labels and filters show the matching finding", async ({ page }) => {
  await openReport(page, {
    "GET /runs/run-1": () => ({ json: FINISHED }),
    "GET /runs/run-1/findings": () => ({
      json: reportRows({ ...DONE, A1: "issue_found", A2: "not_applicable", A3: "no_issue_found" }),
    }),
  });
  for (const [id, label] of [
    ["A1", "Issue found"],
    ["A2", "Not applicable"],
    ["A3", "No issue found"],
  ]) {
    const chip = page.getByRole("button", { name: label + " 1", exact: true });
    await chip.click();
    await expect(page.getByTestId("report-row")).toHaveCount(1);
    await expect(row(page, id)).toContainText(label);
    await chip.click();
  }
});

test("report shows required element counts", async ({ page }) => {
  await openReport(page, {
    "GET /runs/run-1": () => ({ json: FINISHED }),
    "GET /runs/run-1/findings": () => ({
      json: reportRows({ G1: "partial_evidence" }).map((r) =>
        r.check_id === "G1" ? { ...r, elements_met: 4, elements_required: 6 } : r),
    }),
  });
  await expect(row(page, "G1")).toContainText("4/6");
});

test("D99 counts pending issues and displays separate question answers", async ({ page }) => {
  await openReport(page, {
    "GET /runs/run-1": () => ({ json: FINISHED }),
    "GET /runs/run-1/findings": () => ({
      json: reportRows({ G1: "inconsistent", A1: {status: "issue_found", reviewed: true} })
        .map(r => ({...r, review_reasons: r.id ? ["unreadable diagram"] : []})),
    }),
    "GET /findings/f-G1": () => ({json: {
      id: "f-G1", run_id: "run-1", check_id: "G1", status: "inconsistent",
      review_reasons: ["unreadable diagram"], missing_aspects: ["G1.4/frequency/single"],
      elements: [{id: "G1.4", text: "Reporting", required: true, questions: [
        {question_key: "method", object_id: "board", text: "Method", answer: "present", evidence: []},
        {question_key: "frequency", object_id: "board", text: "Frequency", answer: "absent", evidence: []},
      ]}],
    }}),
  });
  await expect(row(page, "G1")).toContainText("Awaiting review");
  await expect(row(page, "A1")).toContainText("Reviewed");
  await expect(page.getByText(/Draft .1 item awaiting review/)).toBeVisible();
  await page.goto("/findings/f-G1");
  const table = page.getByRole("table", { name: "Elements" });
  for (const text of ["G1.4", "board", "Method", "Present", "Frequency", "Absent"]) {
    await expect(table).toContainText(text);
  }
  await expect(page.getByText("unreadable diagram")).toBeVisible();
  await expect(page.getByText("G1.4/frequency/single")).toBeVisible();
});

test("finding shows element answers and linked quotes", async ({ page }) => {
  const card = { element_id: "M1.3", filename: "Annual.pdf", pdf_page: 8, quote: "We applied first-year relief.", link: "/packs/p/documents/d/file#page=8" };
  await mockApi(page, {
    "GET /findings/f-M1": () => ({ json: {
      id: "f-M1", run_id: "run-1", check_id: "M1", status: "partial_evidence",
      elements: [
        { id: "M1.3", text: "Scope 3 emissions", required: true, answer: "relief", relief_id: "scope3_first_year", note: "First year", evidence: [card] },
        { id: "M1.4", text: "Measurement", required: true, answer: "unclear", evidence: [] },
      ],
    } }),
  });
  await page.goto("/findings/f-M1");
  const table = page.getByRole("table", { name: "Elements" });
  for (const value of ["M1.3", "Scope 3 emissions", "Required", "Relief applied", "scope3_first_year", "First year", card.quote, "Unclear"]) {
    await expect(table).toContainText(value);
  }
  await expect(table.getByRole("link", { name: /Open PDF/ })).toHaveAttribute("href", "/api" + card.link);
});
