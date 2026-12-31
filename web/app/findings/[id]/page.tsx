"use client";

import Link from "next/link";
import { useParams, useRouter } from "next/navigation";
import { Fragment, useEffect } from "react";

import { useUser } from "@/components/user-context";
import type { FindingDetail } from "@/lib/api";
import { ELEMENT_ANSWER } from "@/lib/format";
import { findingLabel } from "@/lib/report";
import { useLoad } from "@/lib/use-load";

export default function FindingPage() {
  const { id } = useParams<{ id: string }>();
  const router = useRouter();
  const { handle, setFlash } = useUser();
  const finding = useLoad<FindingDetail>(`/findings/${id}`, handle);

  const denied = finding.state === "error" && finding.error.status === 404;
  useEffect(() => {
    if (denied) {
      setFlash(`You don't have access to that page as ${handle}.`);
      router.replace("/");
    }
  }, [denied, handle, router, setFlash]);

  if (finding.state === "loading" || denied) {
    return <div aria-busy="true" className="h-24 animate-pulse rounded bg-slate-200" />;
  }
  if (finding.state === "error") {
    return (
      <div role="alert" className="rounded border border-red-200 bg-red-50 p-4 text-red-900">
        <p>Couldn&apos;t load this finding.</p>
        <button className="mt-2 underline" onClick={finding.reload}>
          Retry
        </button>
      </div>
    );
  }
  const f = finding.data;
  return (
    <section className="space-y-4">
      <h1 className="text-2xl font-semibold">
        {f.check_id} · {findingLabel(f.status)}
      </h1>
      {f.review_reasons?.length ? (
        <section className="rounded border border-amber-200 bg-amber-50 p-4">
          <h2 className="font-semibold">Review reasons</h2>
          <ul className="list-disc pl-5 wrap-anywhere">
            {f.review_reasons.map((reason) => <li key={reason}>{reason}</li>)}
          </ul>
        </section>
      ) : null}
      {f.missing_aspects?.length ? (
        <section>
          <h2 className="font-semibold">Missing information</h2>
          <ul className="list-disc pl-5 wrap-anywhere">
            {f.missing_aspects.map((item, i) => <li key={i}>{item}</li>)}
          </ul>
        </section>
      ) : null}
      {f.elements?.length ? (
        <div className="overflow-x-auto rounded border border-slate-200">
          <table className="w-full text-left text-sm">
            <caption className="p-4 text-left text-lg font-semibold">Elements</caption>
            <thead className="bg-slate-100 text-slate-700">
              <tr>
                {["ID", "Requirement", "Text", "Answer", "Relief ID", "Note"].map((title) => (
                  <th key={title} scope="col" className="p-3">{title}</th>
                ))}
              </tr>
            </thead>
            {f.elements.map((element) => (
              <tbody key={element.id} className="border-t border-slate-200">
                {("questions" in element ? element.questions : [element]).map((answer, i) => (
                  <Fragment key={"question_key" in answer ? JSON.stringify([answer.question_key, answer.object_id]) : element.id}>
                    <tr className="align-top">
                      {i === 0 ? (
                        <>
                          <th scope="rowgroup" className="p-3">{element.id}</th>
                          <td className="p-3">{element.required ? "Required" : "Optional"}</td>
                        </>
                      ) : <td colSpan={2} />}
                      <td className="min-w-60 p-3 wrap-anywhere">
                        {"question_key" in answer && (
                          <div className="mb-1 text-xs text-slate-600">
                            {answer.question_key} · {answer.object_id}
                          </div>
                        )}
                        {answer.text}
                      </td>
                      <td className="p-3 font-medium">{ELEMENT_ANSWER[answer.answer]}</td>
                      <td className="p-3 wrap-anywhere">{answer.relief_id ?? "—"}</td>
                      <td className="p-3 wrap-anywhere">{answer.note ?? "—"}</td>
                    </tr>
                    {answer.evidence.map((card) => (
                      <tr key={card.id}>
                        <td colSpan={6} className="px-4 pb-4">
                          <blockquote className="border-l-2 border-slate-300 pl-3 wrap-anywhere">
                            <p>{card.quote}</p>
                            <footer className="mt-1 text-xs text-slate-600">
                              {card.filename} · p. {card.pdf_page}
                              {card.verified === false && " · Unverified quote"}
                              <a className="ml-3 underline" href={`/api${card.link}`} target="_blank" rel="noopener noreferrer">
                                Open PDF
                              </a>
                            </footer>
                          </blockquote>
                        </td>
                      </tr>
                    ))}
                  </Fragment>
                ))}
              </tbody>
            ))}
          </table>
        </div>
      ) : (
        <p className="text-slate-600">The finding detail and review page isn&apos;t built yet.</p>
      )}
      <Link href={`/runs/${f.run_id}/report`} className="underline">
        Back to the report
      </Link>
    </section>
  );
}
