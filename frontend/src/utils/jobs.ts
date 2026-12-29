import type { JobStatus } from "../types/local";

// Mirrors JobCreateRequest._MAX_PASTED_CHARS in backend/app/schemas/job_api.py.
export const MAX_PASTED_CHARS = 500_000;

// Mirrors public_max_input_chars in backend/app/core/config.py.
export const MAX_PUBLIC_PASTED_CHARS = 120_000;

// Jobs whose source is pasted text carry this prefix on source_url instead of a real address.
const MANUAL_SOURCE_PREFIX = "manual:";

export function isManualSource(sourceUrl: string): boolean {
  return sourceUrl.startsWith(MANUAL_SOURCE_PREFIX);
}

export function manualSourceTitle(sourceUrl: string): string {
  return sourceUrl.slice(MANUAL_SOURCE_PREFIX.length);
}

export function splitProviderModel(value: string): { provider: string; modelName: string } {
  const [provider, ...rest] = value.split(":");
  return {
    provider,
    modelName: rest.join(":"),
  };
}

// A job is in progress from the moment it is queued until it reaches a terminal state. Every
// caller needs both halves, and treating `running` as finished is what silently stops polling.
export function isJobInProgress(status: JobStatus): boolean {
  return status === "pending" || status === "running";
}
