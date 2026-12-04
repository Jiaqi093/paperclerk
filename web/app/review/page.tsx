"use client";

// The review queue: documents waiting for a person, one at a time. Confirm or correct one and
// the next opens; skip leaves it in the queue for later.

import { useCallback, useEffect, useRef, useState } from "react";
import DocumentReview from "@/app/components/DocumentReview";
import { api, type ReviewItem } from "@/lib/api";

function summary(item: ReviewItem): string {
  if (item.extraction_id === null) return "No answer";
  const amount =
    item.amount == null ? null : `${item.currency ?? ""} ${item.amount.toFixed(2)}`.trim();
  return [item.doc_type, item.vendor, amount].filter(Boolean).join(" · ");
}

export default function ReviewPage() {
  const [queue, setQueue] = useState<ReviewItem[] | null>(null);
  const [selected, setSelected] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null); // the queue couldn't be loaded
  const [stale, setStale] = useState(false); // a reload failed: the list shown may be old
  const loaded = useRef(false);

  const load = useCallback(async (keepIndex?: number) => {
    try {
      const q = await api.review();
      loaded.current = true;
      setQueue(q);
      setError(null);
      setStale(false);
      setSelected((current) => {
        if (current !== null && q.some((i) => i.document_id === current)) return current;
        if (q.length === 0) return null;
        // The one now where the saved one was, else the last.
        const at = Math.min(keepIndex ?? 0, q.length - 1);
        return q[at].document_id;
      });
    } catch (e) {
      // Keep the list already shown; only a first load with nothing to show is an error.
      if (loaded.current) setStale(true);
      else setError(e instanceof Error ? e.message : String(e));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const index = queue?.findIndex((i) => i.document_id === selected) ?? -1;
  const move = useCallback(
    (step: number) => {
      if (!queue || queue.length === 0) return;
      const next = (Math.max(index, 0) + step + queue.length) % queue.length;
      setSelected(queue[next].document_id);
    },
    [queue, index],
  );

  // J next, K previous. Not while typing in a field. (The arrow keys still scroll.)
  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      const t = e.target;
      if (t instanceof HTMLElement && ["INPUT", "SELECT", "TEXTAREA"].includes(t.tagName)) return;
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.key === "j" || e.key === "J") {
        e.preventDefault();
        move(1);
      } else if (e.key === "k" || e.key === "K") {
        e.preventDefault();
        move(-1);
      }
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [move]);

  if (error) {
    return (
      <p className="text-sm text-red-600">
        Can&apos;t reach the backend ({error}). Is{" "}
        <code className="rounded bg-zinc-100 px-1">paperclerk serve</code> running?
      </p>
    );
  }
  if (queue === null) return <p className="text-sm text-zinc-500">Loading…</p>;
  if (queue.length === 0) {
    return (
      <section className="mx-auto max-w-5xl">
        <h1 className="text-2xl font-semibold">Review</h1>
        <p className="mt-2 text-zinc-600">Nothing is waiting for you.</p>
      </section>
    );
  }

  return (
    <section className="grid gap-4 lg:grid-cols-[16rem_minmax(0,1fr)]">
      <aside className="min-w-0">
        <h1 className="mb-2 text-lg font-semibold">
          Review <span className="text-sm font-normal text-zinc-500">({queue.length})</span>
        </h1>
        {stale && (
          <p className="mb-2 text-xs text-amber-700">
            Couldn&apos;t refresh the list.{" "}
            <button onClick={() => void load(Math.max(index, 0))} className="text-blue-600 hover:underline">
              Try again
            </button>
          </p>
        )}
        <ul className="max-h-[80vh] space-y-1 overflow-auto">
          {queue.map((item) => (
            <li key={item.document_id}>
              <button
                onClick={(e) => {
                  setSelected(item.document_id);
                  e.currentTarget.blur(); // so Enter and S act on the document, not this button
                }}
                className={`w-full rounded px-2 py-1.5 text-left text-sm ${
                  item.document_id === selected ? "bg-blue-50 ring-1 ring-blue-300" : "hover:bg-zinc-50"
                }`}
              >
                <span className="block truncate font-medium" title={item.file_name}>
                  {item.file_name || `Document ${item.document_id}`}
                </span>
                <span className="block truncate text-xs text-zinc-500">{summary(item)}</span>
                <span className="block truncate text-xs text-amber-700" title={item.reasons.join("\n")}>
                  {item.reasons[0]}
                  {item.reasons.length > 1 ? ` (+${item.reasons.length - 1})` : ""}
                </span>
              </button>
            </li>
          ))}
        </ul>
      </aside>
      {selected !== null && (
        <DocumentReview
          key={selected}
          docId={selected}
          onSaved={() => {
            // It's done: off the list now, the next one open, whether or not the refresh works.
            const saved = selected;
            const rest = queue.filter((i) => i.document_id !== saved);
            setQueue(rest);
            setSelected(rest.length ? rest[Math.min(Math.max(index, 0), rest.length - 1)].document_id : null);
            void load(index);
          }}
          onSkip={() => move(1)}
        />
      )}
    </section>
  );
}
