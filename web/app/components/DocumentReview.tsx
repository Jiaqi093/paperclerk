"use client";

// One document next to its answer: the original (or its text, with the model's quotes marked)
// and the fields, to confirm as they are, correct, or fill in. Used by the review queue and by
// a document's own page (an answer already in the library can be corrected too).

import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import {
  api,
  ApiError,
  DOC_TYPES,
  fileUrl,
  PERIODS,
  REVIEW_CHANGED,
  type Answer,
  type DocType,
  type DateFound,
  type DocumentDetail,
  type Fields,
  type Period,
} from "@/lib/api";

type Form = {
  doc_type: DocType | "";
  vendor: string;
  amount: string;
  currency: string;
  issue_date: string;
  due_date: string;
  is_recurring: "" | "yes" | "no";
  period: Period | "";
};

// The fields the model quotes, and how review reasons name them ("amount: quote not in ...").
const QUOTED = [
  { field: "vendor", label: "company" },
  { field: "amount", label: "amount" },
  { field: "issue_date", label: "issue date" },
  { field: "due_date", label: "due date" },
] as const;
type Quoted = (typeof QUOTED)[number]["field"];

// "Not a bill": kept as disposable, with no amount or dates (the company stays).
function notABill(f: Form): Form {
  return { ...f, doc_type: "disposable", amount: "", currency: "", issue_date: "", due_date: "",
    is_recurring: "", period: "" };
}

function toForm(a: Answer | null): Form {
  return {
    doc_type: a?.doc_type ?? "",
    vendor: a?.vendor ?? "",
    amount: a?.amount == null ? "" : String(a.amount),
    currency: a?.currency ?? "",
    issue_date: a?.issue_date ?? "",
    due_date: a?.due_date ?? "",
    is_recurring: a?.is_recurring == null ? "" : a.is_recurring ? "yes" : "no",
    period: a?.period ?? "",
  };
}

function toFields(f: Form): Fields | string {
  if (!f.doc_type) return "Choose what kind of document this is.";
  let amount: number | null = null;
  const raw = f.amount.trim().replace(/\s/g, "");
  if (raw) {
    // 1234.50 or 1,234.50: a point for cents, commas only between thousands. "12,50" is
    // refused rather than read as 1250.
    if (!/^-?(\d+|\d{1,3}(,\d{3})+)(\.\d{1,2})?$/.test(raw)) {
      return "Write the amount like 1234.50 or 1,234.50 (a point before the cents).";
    }
    amount = Number(raw.replace(/,/g, ""));
  }
  const currency = f.currency.trim().toUpperCase();
  if (currency && !/^[A-Z]{3}$/.test(currency)) return "Currency is a 3-letter code, like AUD.";
  return {
    doc_type: f.doc_type,
    vendor: f.vendor.trim() || null,
    amount,
    currency: currency || null,
    issue_date: f.issue_date || null,
    due_date: f.due_date || null,
    is_recurring: f.is_recurring === "" ? null : f.is_recurring === "yes",
    period: f.period || null,
  };
}

// A quote found in the text with spaces and line breaks loosened, ignoring case: what a person
// sees as the same words. (The backend's check is looser still: punctuation, a misread letter
// on scans.)
function quotePattern(quote: string): RegExp | null {
  const words = quote.trim().split(/\s+/).filter(Boolean);
  if (words.length === 0) return null;
  const escaped = words.map((w) => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  return new RegExp(escaped.join("\\s*"), "gi");
}

function highlight(text: string, quotes: string[]): ReactNode[] {
  const ranges: [number, number][] = [];
  for (const q of quotes) {
    const re = quotePattern(q);
    if (!re) continue;
    for (const m of text.matchAll(re)) {
      if (m[0].length > 0) ranges.push([m.index, m.index + m[0].length]);
    }
  }
  ranges.sort((a, b) => a[0] - b[0]);
  const out: ReactNode[] = [];
  let at = 0;
  for (const [start, end] of ranges) {
    if (start < at) continue; // overlaps the previous mark
    if (start > at) out.push(text.slice(at, start));
    out.push(
      <mark key={start} className="rounded bg-yellow-200 px-0.5">
        {text.slice(start, end)}
      </mark>,
    );
    at = end;
  }
  out.push(text.slice(at));
  return out;
}

function Original({ doc }: { doc: DocumentDetail }) {
  const url = fileUrl(doc.id);
  const mime = doc.mime_type ?? "";
  // Is there a local copy? Only the headers are waited for; the body isn't downloaded twice.
  const [missing, setMissing] = useState(false);
  useEffect(() => {
    const ctl = new AbortController();
    fetch(url, { signal: ctl.signal, cache: "no-store" })
      .then((r) => {
        setMissing(!r.ok);
        ctl.abort();
      })
      .catch(() => {});
    return () => ctl.abort();
  }, [url]);
  if (missing) {
    return (
      <p className="p-4 text-sm text-zinc-600">
        The original isn&apos;t available (moved, changed, or only in the cloud). Its text is in
        the Text tab.
      </p>
    );
  }
  if (mime === "application/pdf" || mime === "text/plain") {
    return <iframe src={url} title={doc.file_name} className="h-full w-full rounded border" />;
  }
  if (["image/png", "image/jpeg", "image/webp"].includes(mime)) {
    // eslint-disable-next-line @next/next/no-img-element -- served by the local backend
    return (
      <img
        src={url}
        alt={doc.file_name}
        onError={() => setMissing(true)}
        className="max-h-full max-w-full object-contain"
      />
    );
  }
  return (
    <p className="p-4 text-sm text-zinc-600">
      This type can&apos;t be shown here.{" "}
      <a href={url} className="text-blue-600 hover:underline">
        Download {doc.file_name}
      </a>{" "}
      or use the Text tab.
    </p>
  );
}

function TextView({ doc, quotes }: { doc: DocumentDetail; quotes: string[] }) {
  const all = doc.pages.map((p) => `${p.text}\n${p.ocr_text}`).join("\n");
  return (
    <div className="h-full w-full overflow-auto rounded border p-3 text-sm">
      {quotes.length > 0 && (
        <ul className="mb-3 space-y-0.5 border-b pb-2 text-xs">
          {quotes.map((q, i) => {
            const re = quotePattern(q);
            const found = re !== null && re.test(all);
            return (
              <li key={i} className={found ? "text-zinc-600" : "text-amber-700"}>
                {found ? "✓ marked below: " : "✗ not found as written: "}
                <span className="font-mono">“{q}”</span>
              </li>
            );
          })}
        </ul>
      )}
      {doc.pages.map((p, i) => (
        <div key={i} className="mb-4">
          {doc.pages.length > 1 && <p className="mb-1 text-xs text-zinc-400">Page {i + 1}</p>}
          {p.text.trim() ? (
            <pre className="font-sans whitespace-pre-wrap">{highlight(p.text, quotes)}</pre>
          ) : p.needs_vision ? (
            <p className="text-xs text-zinc-500">Scanned page: no text of its own.</p>
          ) : null}
          {p.ocr_text && (
            <div className="mt-2 rounded bg-zinc-50 p-2">
              <p className="mb-1 text-xs text-zinc-500">
                Recognised on this Mac (OCR, used to check answers, never sent to the model)
              </p>
              <pre className="font-sans whitespace-pre-wrap">{highlight(p.ocr_text, quotes)}</pre>
            </div>
          )}
        </div>
      ))}
    </div>
  );
}

const input =
  "w-full rounded border border-zinc-300 px-2 py-1 text-sm focus:border-blue-500 focus:outline-none";

function Field({
  label,
  quote,
  problems,
  children,
  after,
}: {
  label: string;
  quote?: string | null;
  problems?: string[];
  children: ReactNode;
  after?: ReactNode; // shown under the control, outside its label (buttons can't be in one)
}) {
  return (
    <div>
      <label className="block">
        <span className="text-xs font-medium text-zinc-600">{label}</span>
        {children}
      </label>
      {after}
      {quote && (
        <span className="mt-0.5 block truncate text-xs text-zinc-500" title={quote}>
          Quoted: <span className="font-mono">“{quote}”</span>
        </span>
      )}
      {problems?.map((p, i) => (
        <span key={i} className="mt-0.5 block text-xs text-amber-700">
          ⚠ {p}
        </span>
      ))}
    </div>
  );
}

function shortDate(iso: string): string {
  const [y, m, d] = iso.split("-").map(Number);
  // One fixed form ("12 Jan 2026"), whatever the browser's language: no month-day mix-ups.
  return new Date(y, m - 1, d).toLocaleDateString("en-GB", {
    day: "numeric",
    month: "short",
    year: "numeric",
  });
}

// A date box. Empty says so ("not given"), not a date-like placeholder the browser draws, which
// can look like today's date; while typing, the browser's own field shows.
function DateInput({ value, onChange }: { value: string; onChange: (value: string) => void }) {
  return (
    <span className="relative flex items-center gap-1">
      <input
        type="date"
        className={`peer ${input} ${value ? "" : "text-transparent focus:text-inherit"}`}
        value={value}
        onChange={(e) => onChange(e.target.value)}
      />
      {!value && (
        <span className="pointer-events-none absolute left-2 text-sm text-zinc-400 italic peer-focus:hidden">
          not given
        </span>
      )}
    </span>
  );
}

// The dates written in the document: one click puts one in the box, so a date is taken from the
// page, never made up, and a person picked it.
function DateChoices({
  label,
  value,
  onChange,
  found,
}: {
  label: string;
  value: string;
  onChange: (value: string) => void;
  found: DateFound[];
}) {
  const others = found.filter((d) => d.iso !== value);
  const what = label.toLowerCase();
  if (others.length === 0 && !value) return null;
  return (
    <div
      role="group"
      aria-label={`Dates in the document, for the ${what}`}
      className="mt-1 flex flex-wrap items-center gap-1 text-xs"
    >
      {value && (
        <button
          type="button"
          onClick={() => onChange("")}
          className="mr-1 text-zinc-500 hover:underline"
          aria-label={`Clear the ${what}`}
        >
          Clear
        </button>
      )}
      {others.length > 0 && (
        <span className="text-zinc-500" aria-hidden>
          In the document:
        </span>
      )}
      {others.map((d) => (
        <button
          key={d.iso}
          type="button"
          onClick={() => onChange(d.iso)}
          title={`“${d.context}”`}
          aria-label={`Use ${shortDate(d.iso)} as the ${what} (written “${d.printed}”)`}
          className="rounded border border-zinc-300 bg-white px-1.5 py-0.5 hover:border-blue-500 hover:text-blue-700"
        >
          {d.printed}
          {d.printed !== shortDate(d.iso) && (
            <span className="text-zinc-400"> · {shortDate(d.iso)}</span>
          )}
        </button>
      ))}
    </div>
  );
}

function isTyping(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  return ["INPUT", "SELECT", "TEXTAREA"].includes(target.tagName) || target.isContentEditable;
}

export default function DocumentReview({
  docId,
  onSaved,
  onSkip,
}: {
  docId: number;
  onSaved?: () => void;
  onSkip?: () => void; // shown only in the queue: leave it there for now
}) {
  const [doc, setDoc] = useState<DocumentDetail | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [form, setForm] = useState<Form>(toForm(null));
  const [tab, setTab] = useState<"original" | "text">("original");
  const [saving, setSaving] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [changedElsewhere, setChangedElsewhere] = useState(false);
  // Warnings from the last try, and what was being saved, to save anyway.
  const [warned, setWarned] = useState<{ warnings: string[]; notBill: boolean } | null>(null);

  const load = useCallback(async () => {
    try {
      const d = await api.document(docId);
      setDoc(d);
      setForm(toForm(d.answer));
      setLoadError(null);
    } catch (e) {
      setDoc(null);
      setLoadError(e instanceof ApiError && e.status === 404 ? "No such document." : String(e));
    }
    setProblem(null);
    setWarned(null);
    setChangedElsewhere(false);
  }, [docId]);

  useEffect(() => {
    let live = true;
    setDoc(null);
    api
      .document(docId)
      .then((d) => {
        if (!live) return;
        setDoc(d);
        setForm(toForm(d.answer));
        setLoadError(null);
      })
      .catch((e) => {
        if (live) setLoadError(e instanceof ApiError && e.status === 404 ? "No such document." : String(e));
      });
    setProblem(null);
    setWarned(null);
    setChangedElsewhere(false);
    setTab("original");
    return () => {
      live = false;
    };
  }, [docId]);

  const answer = doc?.answer ?? null;
  const unchanged = useMemo(
    () => JSON.stringify(toFields(form)) === JSON.stringify(toFields(toForm(answer))),
    [form, answer],
  );

  const inFlight = useRef(false);
  const save = useCallback(
    async (notBill = false, force = false) => {
      if (!doc || inFlight.current) return;
      const fields = toFields(notBill ? notABill(form) : form);
      if (typeof fields === "string") {
        setProblem(fields);
        return;
      }
      inFlight.current = true;
      setSaving(true);
      setProblem(null);
      try {
        const r = await api.verify(doc.id, {
          ...fields,
          based_on: doc.answer?.id ?? null,
          force,
        });
        if (r.saved) {
          setWarned(null);
          window.dispatchEvent(new Event(REVIEW_CHANGED));
          if (onSaved) onSaved();
          else await load();
        } else {
          setWarned({ warnings: r.warnings, notBill });
        }
      } catch (e) {
        if (e instanceof ApiError && e.status === 409) setChangedElsewhere(true);
        else if (e instanceof ApiError && e.detail) setProblem(e.detail);
        else setProblem(e instanceof Error ? e.message : String(e));
      } finally {
        inFlight.current = false;
        setSaving(false);
      }
    },
    [doc, form, onSaved, load],
  );

  const nothingToSave = !!answer?.human_verified && unchanged;

  // In the queue only: Enter confirms (or saves the correction), S skips. Not while typing.
  useEffect(() => {
    const skip = onSkip;
    if (!skip) return;
    const onKey = (e: KeyboardEvent) => {
      if (isTyping(e.target) || e.metaKey || e.ctrlKey || e.altKey || e.repeat) return;
      // On a focused button or link Enter presses it; the shortcut is for the page itself.
      if (
        e.key === "Enter" &&
        e.target instanceof Element &&
        e.target.closest("a, button, [role=button]")
      )
        return;
      if (e.key === "Enter") {
        e.preventDefault();
        if (!nothingToSave) void save();
      } else if (e.key === "s" || e.key === "S") {
        e.preventDefault();
        skip();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [save, onSkip, nothingToSave]);

  if (loadError) return <p className="text-sm text-red-600">{loadError}</p>;
  if (!doc) return <p className="text-sm text-zinc-500">Loading…</p>;

  const quotes = QUOTED.map(({ field }) => answer?.evidence?.[field]).filter(
    (q): q is string => !!q,
  );
  const fieldProblems = (label: string) =>
    (answer?.reasons ?? [])
      .filter((r) => r.startsWith(`${label}:`))
      .map((r) => r.slice(label.length + 1).trim());
  const general = (answer?.reasons ?? []).filter(
    (r) => !QUOTED.some(({ label }) => r.startsWith(`${label}:`)),
  );
  const quote = (field: Quoted) => answer?.evidence?.[field] ?? null;
  // A change means the last warnings were about other values: they're asked about again.
  const edit = (change: Partial<Form>) => {
    setForm((f) => ({ ...f, ...change }));
    setWarned(null);
    setProblem(null);
  };
  const set = (key: keyof Form) => (e: { target: { value: string } }) =>
    edit({ [key]: e.target.value });

  return (
    <div className="grid min-w-0 gap-4 lg:grid-cols-[minmax(0,1fr)_22rem]">
      <div className="flex h-[80vh] min-w-0 flex-col">
        <div className="mb-2 flex items-center gap-2 text-sm">
          <strong className="mr-2 truncate" title={doc.file_name}>
            {doc.file_name || `Document ${doc.id}`}
          </strong>
          {(["original", "text"] as const).map((t) => (
            <button
              key={t}
              onClick={() => setTab(t)}
              aria-pressed={tab === t}
              className={`rounded px-2 py-0.5 ${tab === t ? "bg-zinc-800 text-white" : "text-zinc-600 hover:bg-zinc-100"}`}
            >
              {t === "original" ? "Original" : "Text"}
            </button>
          ))}
        </div>
        <div className="flex min-h-0 flex-1 items-start justify-center overflow-hidden">
          {tab === "original" ? <Original doc={doc} /> : <TextView doc={doc} quotes={quotes} />}
        </div>
      </div>

      <div className="min-w-0 space-y-3">
        {answer?.human_verified && (
          <p className="rounded bg-green-50 p-2 text-xs text-green-800">
            Checked by you{answer.created_at ? ` (${answer.created_at.slice(0, 10)})` : ""}.
            Changing it saves a new answer.
          </p>
        )}
        {!answer && (
          <p className="rounded bg-amber-50 p-2 text-xs text-amber-800">
            The model gave no answer{doc.failure ? ` (${doc.failure})` : ""}. Fill it in.
          </p>
        )}
        {general.length > 0 && (
          <ul className="rounded bg-amber-50 p-2 text-xs text-amber-800">
            {general.map((r, i) => (
              <li key={i}>⚠ {r}</li>
            ))}
          </ul>
        )}
        {answer && !answer.human_verified && (
          <p className="text-xs text-zinc-500">
            Read by {answer.model ?? "?"} · confidence {answer.confidence.toFixed(2)}
          </p>
        )}

        <Field label="Type">
          <select className={input} value={form.doc_type} onChange={set("doc_type")}>
            <option value="">Choose…</option>
            {DOC_TYPES.map((t) => (
              <option key={t} value={t}>
                {t}
              </option>
            ))}
          </select>
        </Field>
        <Field label="Company" quote={quote("vendor")} problems={fieldProblems("company")}>
          <input className={input} value={form.vendor} onChange={set("vendor")} />
        </Field>
        <div className="grid grid-cols-[minmax(0,1fr)_5rem] gap-2">
          <Field label="Amount" quote={quote("amount")} problems={fieldProblems("amount")}>
            <input className={input} inputMode="decimal" value={form.amount} onChange={set("amount")} />
          </Field>
          <Field label="Currency">
            <input
              className={input}
              value={form.currency}
              maxLength={3}
              onChange={(e) => edit({ currency: e.target.value.toUpperCase() })}
            />
          </Field>
        </div>
        <Field
          label="Issue date"
          quote={quote("issue_date")}
          problems={fieldProblems("issue date")}
          after={
            <DateChoices
              label="Issue date"
              value={form.issue_date}
              onChange={(v) => edit({ issue_date: v })}
              found={doc.dates}
            />
          }
        >
          <DateInput value={form.issue_date} onChange={(v) => edit({ issue_date: v })} />
        </Field>
        <Field
          label="Due date"
          quote={quote("due_date")}
          problems={fieldProblems("due date")}
          after={
            <DateChoices
              label="Due date"
              value={form.due_date}
              onChange={(v) => edit({ due_date: v })}
              found={doc.dates}
            />
          }
        >
          <DateInput value={form.due_date} onChange={(v) => edit({ due_date: v })} />
        </Field>
        <div className="grid grid-cols-2 gap-2">
          <Field label="Recurring">
            <select className={input} value={form.is_recurring} onChange={set("is_recurring")}>
              <option value="">Unknown</option>
              <option value="yes">Yes</option>
              <option value="no">No</option>
            </select>
          </Field>
          <Field label="Period">
            <select className={input} value={form.period} onChange={set("period")}>
              <option value="">None</option>
              {PERIODS.map((p) => (
                <option key={p} value={p}>
                  {p}
                </option>
              ))}
            </select>
          </Field>
        </div>

        {problem && <p className="text-sm text-red-600">{problem}</p>}
        {changedElsewhere && (
          <p className="text-sm text-amber-700">
            This answer changed since you opened it (read again, or saved in another window).{" "}
            <button onClick={() => void load()} className="text-blue-600 hover:underline">
              Reload it
            </button>
          </p>
        )}
        {warned && (
          <div className="rounded border border-amber-300 bg-amber-50 p-2 text-sm text-amber-900">
            <p className="font-medium">Are you sure?</p>
            <ul className="my-1 list-disc pl-5 text-xs">
              {warned.warnings.map((w, i) => (
                <li key={i}>{w}</li>
              ))}
            </ul>
            <button
              onClick={() => void save(warned.notBill, true)}
              disabled={saving}
              className="rounded bg-amber-600 px-2 py-1 text-xs font-medium text-white hover:bg-amber-700"
            >
              Save anyway
            </button>
            <button onClick={() => setWarned(null)} className="ml-2 text-xs text-zinc-600 hover:underline">
              Go back and fix
            </button>
          </div>
        )}

        <div className="flex flex-wrap items-center gap-2 pt-1">
          <button
            onClick={() => void save()}
            disabled={saving || nothingToSave}
            className="rounded-md bg-blue-600 px-3 py-1.5 text-sm font-medium text-white hover:bg-blue-700 disabled:opacity-60"
          >
            {saving
              ? "Saving…"
              : nothingToSave
                ? "Checked"
                : !answer
                  ? "Save"
                  : unchanged
                    ? "Confirm"
                    : "Save correction"}
          </button>
          <button
            onClick={() => void save(true)}
            disabled={saving || (nothingToSave && form.doc_type === "disposable")}
            className="rounded-md border px-3 py-1.5 text-sm hover:bg-zinc-50 disabled:opacity-60"
            title="Mark it disposable, with no amount or dates"
          >
            Not a bill
          </button>
          {onSkip && (
            <button onClick={onSkip} className="text-sm text-zinc-600 hover:underline">
              Skip
            </button>
          )}
        </div>
        {onSkip && (
          <p className="text-xs text-zinc-400">
            Keys: Enter confirm · S skip · J/K next/previous
          </p>
        )}
      </div>
    </div>
  );
}
