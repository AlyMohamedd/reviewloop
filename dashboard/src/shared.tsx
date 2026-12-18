import type { ReactNode } from "react";
import type { Counts, Loaded } from "./api";

/** What every view needs to call the API. */
export interface Session {
  /** The API token, or null when the HttpOnly session cookie is the credential. */
  token: string | null;
  onUnauthorized: () => void;
}

export function Load<T>({ from, children }: { from: Loaded<T>; children: (data: T) => ReactNode }) {
  if (from.error !== undefined) {
    return (
      <p role="alert" className="problem">
        {from.error} <button onClick={from.retry}>Try again</button>
      </p>
    );
  }
  return from.data === undefined ? <p className="quiet">Loading…</p> : <>{children(from.data)}</>;
}

export function Badge({ kind, children }: { kind: string; children: ReactNode }) {
  return <span className={`badge ${kind}`}>{children}</span>;
}

export function time(value: string | null): string {
  return value === null ? "-" : `${value.slice(0, 19).replace("T", " ")} UTC`;
}

export function duration(ms: number | null): string {
  if (ms === null) return "-";
  return ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(1)} s`;
}

export function severities(counts: Counts): string {
  return `${counts.error} error, ${counts.warning} warning, ${counts.info} info`;
}
