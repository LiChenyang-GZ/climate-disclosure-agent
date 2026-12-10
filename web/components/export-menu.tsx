"use client";

import { useState } from "react";

import { EXPORT_FORMATS, type ExportFormat } from "@/lib/report";

/** Export: pick Markdown / JSON / CSV, download report.<ext> (PRD 6.6). */
export function ExportMenu({ runId }: { runId: string }) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);

  async function download(format: ExportFormat) {
    setOpen(false);
    setBusy(true);
    setFailed(false);
    try {
      const response = await fetch(`/api/runs/${runId}/export?format=${format}`, { cache: "no-store" });
      if (!response.ok) throw new Error(String(response.status));
      const url = URL.createObjectURL(await response.blob());
      const link = document.createElement("a");
      link.href = url;
      link.download = `report.${format}`;
      document.body.appendChild(link);
      link.click();
      link.remove();
      URL.revokeObjectURL(url);
    } catch {
      setFailed(true);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="relative">
      <button
        onClick={() => setOpen((v) => !v)}
        disabled={busy}
        aria-expanded={open}
        aria-haspopup="menu"
        className="rounded border border-slate-300 px-4 py-2 text-sm disabled:opacity-50"
      >
        {busy ? "Exporting…" : "Export"}
      </button>
      {open && (
        <div role="menu" className="absolute right-0 z-10 mt-1 w-36 rounded border border-slate-200 bg-white py-1 text-sm shadow">
          {EXPORT_FORMATS.map(({ format, label }) => (
            <button
              key={format}
              role="menuitem"
              onClick={() => download(format)}
              className="block w-full px-3 py-1 text-left hover:bg-slate-100"
            >
              {label}
            </button>
          ))}
        </div>
      )}
      {failed && (
        <p role="alert" className="absolute right-0 mt-1 w-48 text-right text-sm text-red-700">
          Export failed. Try again.
        </p>
      )}
    </div>
  );
}
