// Typed client for the FastAPI backend (src/paperclerk/api/app.py). Keep in sync with its models.

const BASE = process.env.NEXT_PUBLIC_API_URL ?? "http://127.0.0.1:8000";

export type Health = { status: string; version: string };

export type DocumentOut = {
  id: number;
  path: string | null;
  source: "local" | "gmail";
  mime_type: string | null;
  size_bytes: number | null;
  parse_status: "ok" | "unsupported" | "failed" | null;
  parse_error: string | null;
  needs_vision: boolean;
  created_at: string;
};

export type ScanOut = {
  seen: number;
  new: number;
  updated: number;
  removed: number;
  skipped: string[];
  failed: string[];
  cloud_only: string[];
  reasons: Record<string, string>;
};

export const DOC_TYPES = [
  "invoice",
  "receipt",
  "subscription",
  "statement",
  "contract",
  "important",
  "work",
  "disposable",
  "other",
] as const;
export type DocType = (typeof DOC_TYPES)[number];

export const PERIODS = ["weekly", "monthly", "quarterly", "yearly"] as const;
export type Period = (typeof PERIODS)[number];

// The values the model reads from a document, and that a person confirms or corrects.
export type Fields = {
  doc_type: DocType;
  vendor: string | null;
  amount: number | null;
  currency: string | null;
  issue_date: string | null; // YYYY-MM-DD
  due_date: string | null;
  is_recurring: boolean | null;
  period: Period | null;
};

export type ReviewItem = {
  document_id: number;
  extraction_id: number | null; // null: the model gave no answer; fill it in
  file_name: string;
  reasons: string[];
  doc_type: DocType | null;
  vendor: string | null;
  amount: number | null;
  currency: string | null;
  issue_date: string | null;
  due_date: string | null;
  confidence: number | null;
};

export type Evidence = {
  vendor: string | null;
  amount: string | null;
  issue_date: string | null;
  due_date: string | null;
};

export type Answer = Fields & {
  id: number;
  confidence: number;
  model: string | null; // null: a person's answer
  human_verified: boolean;
  reasons: string[]; // why it's in review; [] when it went into the library
  evidence: Evidence | null; // the model's quote for each value
  created_at: string;
};

export type PageOut = { text: string; needs_vision: boolean; ocr_text: string };

export type DocumentDetail = {
  id: number;
  file_name: string;
  mime_type: string | null;
  source: string;
  parse_status: string | null;
  pages: PageOut[];
  answer: Answer | null;
  in_review: boolean;
  failure: string | null; // the last failed read, when there's no answer
};

export type VerifyIn = Fields & { based_on: number | null; force: boolean };
export type VerifyOut = { saved: boolean; extraction_id: number | null; warnings: string[] };

export type Job = {
  id: number;
  kind: "scan" | "extract";
  status: "queued" | "running" | "done" | "failed" | "stopped" | "interrupted";
  params: Record<string, unknown>;
  done: number; // files (scan) or documents (read) dealt with
  total: number | null; // null: not known yet (a scan)
  current: string | null; // the file being worked on
  cost_usd: number | null;
  result: Record<string, unknown> | null;
  error: string | null;
  stop_requested: boolean;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
};

export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly detail: string | null = null, // the backend's reason, to show the user
  ) {
    super(message);
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${BASE}${path}`, { cache: "no-store", ...init });
  if (!res.ok) {
    let detail: string | null = null;
    try {
      const body = await res.json();
      if (typeof body.detail === "string") detail = body.detail;
      else if (Array.isArray(body.detail)) {
        // FastAPI's validation errors: [{loc: [..., "amount"], msg: "..."}]
        detail = body.detail
          .map((d: { loc?: unknown[]; msg?: string }) => `${d.loc?.at(-1) ?? ""}: ${d.msg ?? ""}`)
          .join("; ");
      }
    } catch {
      // not JSON: no detail
    }
    throw new ApiError(`${init?.method ?? "GET"} ${path} failed: ${res.status}`, res.status, detail);
  }
  return res.json() as Promise<T>;
}

export const api = {
  health: () => request<Health>("/api/health"),
  documents: (limit = 100) => request<DocumentOut[]>(`/api/documents?limit=${limit}`),
  // A scan runs as a background job: start it, then wait for it to finish.
  scan: async (): Promise<ScanOut> => {
    let job = await request<Job>("/api/jobs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ kind: "scan" }),
    });
    while (job.status === "queued" || job.status === "running") {
      await new Promise((r) => setTimeout(r, 500));
      job = await request<Job>(`/api/jobs/${job.id}`);
    }
    if (job.status !== "done" || !job.result) {
      throw new ApiError(`scan ${job.status}: ${job.error ?? ""}`, 500, job.error);
    }
    return job.result as unknown as ScanOut;
  },
  review: () => request<ReviewItem[]>("/api/review"),
  document: (id: number) => request<DocumentDetail>(`/api/documents/${id}`),
  verify: (id: number, body: VerifyIn) =>
    request<VerifyOut>(`/api/documents/${id}/verify`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }),
};

// The document's own file, to show next to its fields (PDF, image, text; else a download).
export const fileUrl = (id: number) => `${BASE}/api/documents/${id}/file`;

// Tells the nav's review count that an answer was saved.
export const REVIEW_CHANGED = "paperclerk:review-changed";
