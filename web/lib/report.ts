import type { FindingRow, RunDetail } from "./api";
import { FINDING_STATUS } from "./format";

/** PRD 6.6: shown on the report page and in every export. */
export const DISCLAIMER =
  "Climate Disclosure Agent locates evidence to support review. 'No evidence found' is not a compliance conclusion.";

/**
 * A readable label for any finding status. The design discussion may add statuses
 * (e.g. issue_found), so unknown ones fall back to "Issue found" instead of breaking.
 */
export function findingLabel(status: string): string {
  if (status in FINDING_STATUS) return FINDING_STATUS[status as keyof typeof FINDING_STATUS];
  const words = status.replace(/_/g, " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/** Source column: AASB S2 for the standard's checks, ASIC for the regulator's review items. */
export function sourceLabel(standard: string | undefined): string {
  if (!standard) return "—";
  return standard.startsWith("AASB") ? "AASB S2" : "ASIC";
}

/** Findings that still need a reviewer: the rule that keeps a run from Final. */
function pending(row: FindingRow): boolean {
  return row.review_state !== "reviewed" &&
    (row.status === "needs_review" || Boolean(row.review_reasons?.length));
}

export function awaitingReview(rows: FindingRow[]): number {
  return rows.filter(pending).length;
}

/** "Final", or "Draft (2 items awaiting review)". */
export function reportStatus(run: RunDetail, rows: FindingRow[]): string {
  if (run.status === "final") return "Final";
  const pending = awaitingReview(rows);
  if (pending === 0) return "Draft";
  return `Draft (${pending} item${pending === 1 ? "" : "s"} awaiting review)`;
}

export function reviewLabel(row: FindingRow): string {
  if (row.review_state === "reviewed") return "Reviewed";
  if (pending(row)) return "Awaiting review";
  return "—";
}

/** Rows for the run's checks only (all of them when the run covers every check). */
export function runRows(run: RunDetail, rows: FindingRow[]): FindingRow[] {
  if (!run.check_ids) return rows;
  const selected = new Set(run.check_ids);
  return rows.filter((r) => selected.has(r.check_id));
}

const ORDER = Object.keys(FINDING_STATUS);

/** One summary chip per status present, known statuses first in their usual order. */
export function summary(rows: FindingRow[]): { status: string; count: number }[] {
  const counts = new Map<string, number>();
  for (const row of rows) counts.set(row.status, (counts.get(row.status) ?? 0) + 1);
  const rank = (s: string) => (ORDER.includes(s) ? ORDER.indexOf(s) : ORDER.length);
  return [...counts.entries()]
    .sort(([a], [b]) => rank(a) - rank(b) || a.localeCompare(b))
    .map(([status, count]) => ({ status, count }));
}

export const EXPORT_FORMATS = [
  { format: "md", label: "Markdown" },
  { format: "json", label: "JSON" },
  { format: "csv", label: "CSV" },
] as const;

export type ExportFormat = (typeof EXPORT_FORMATS)[number]["format"];
