// The read-only API's JSON shapes (worker/README.md, "API"). Every string in
// them is untrusted: render it as text only.
import { useCallback, useEffect, useState } from "react";

export type Status = "retrying" | "completed" | "skipped" | "dead";
export type Severity = "error" | "warning" | "info";

export type Counts = Record<Severity, number> & { total: number };

interface ReviewBase {
  reviewer: string;
  model: string | null;
  posted: boolean;
  sample: boolean | null;
  truncated: boolean | null;
  created_at: string | null;
  failed_files_count: number;
  dropped_files_count: number;
}

export interface Job<Review> {
  id: number;
  delivery_id: string;
  repo: string | null;
  pr_number: number | null;
  head_sha: string | null;
  action: string | null;
  status: Status;
  attempts: number;
  enqueued_at: string | null;
  started_at: string | null;
  finished_at: string | null;
  duration_ms: number | null;
  error: string | null;
  review: Review | null;
}

export type ListJob = Job<ReviewBase & { findings: Counts }>;

export interface Finding {
  file: string;
  line: number;
  severity: Severity;
  comment: string;
}

export type DetailJob = Job<
  ReviewBase & {
    finding_counts: Counts;
    summary: string;
    findings: Finding[];
    failed_files: string[];
    dropped_files: string[];
    more_dropped_files: boolean | null;
  }
>;

export interface Page {
  items: ListJob[];
  next_before: number | null;
}

export interface Stats {
  jobs: { total: number; by_status: Record<Status, number> };
  reviews: { total: number; posted: number; sample: number; truncated: number };
  findings: Counts;
  average_duration_ms: number | null;
}

export interface Loaded<T> {
  data?: T;
  error?: string;
  retry: () => void;
}

/** Who the session cookie belongs to, or null (no session, or the API is down). */
export async function whoAmI(): Promise<string | null> {
  try {
    const response = await fetch("/auth/me", { cache: "no-store", credentials: "same-origin" });
    if (!response.ok) return null;
    const body = await response.json().catch(() => null);
    return typeof body?.login === "string" ? body.login : null;
  } catch {
    return null;
  }
}

/** Ends the session on the server: the cookie is HttpOnly, only the API can clear it. */
export async function endSession(): Promise<void> {
  try {
    await fetch("/auth/logout", {
      method: "POST",
      // A header that a form on another site cannot send.
      headers: { "X-Requested-With": "reviewloop" },
      credentials: "same-origin",
    });
  } catch {
    // Signed out in this page either way.
  }
}

/** GETs a path of the API. A 401 calls onUnauthorized instead. */
export function useApi<T>(path: string, token: string | null, onUnauthorized: () => void): Loaded<T> {
  const [attempt, setAttempt] = useState(0);
  const key = `${attempt} ${path}`;
  const [result, setResult] = useState<{ key: string; data?: T; error?: string }>({ key: "" });

  useEffect(() => {
    const abort = new AbortController();
    async function load() {
      try {
        const response = await fetch(path, {
          // With a token, no cookies; without one, the session cookie (HttpOnly,
          // so never readable here) goes along to the same origin only.
          headers: token === null ? {} : { Authorization: `Bearer ${token}` },
          cache: "no-store",
          credentials: token === null ? "same-origin" : "omit",
          signal: abort.signal,
        });
        if (abort.signal.aborted) return;
        if (response.status === 401) return onUnauthorized();
        const body = await response.json().catch(() => null);
        if (abort.signal.aborted) return;
        if (response.ok && body !== null) {
          setResult({ key, data: body as T });
        } else {
          const reason = typeof body?.error === "string" ? body.error : "unexpected answer";
          setResult({ key, error: `The API answered ${response.status}: ${reason}.` });
        }
      } catch {
        if (!abort.signal.aborted) setResult({ key, error: "Could not reach the API." });
      }
    }
    void load();
    return () => abort.abort();
  }, [key, path, token, onUnauthorized]);

  const retry = useCallback(() => setAttempt((n) => n + 1), []);
  // An answer to an earlier request is never shown.
  return result.key === key ? { data: result.data, error: result.error, retry } : { retry };
}
