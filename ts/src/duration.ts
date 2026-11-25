/** Human durations in authored documents: `500ms`, `30s`, `5m`, `4h`, `7d`. */

import { SpecError } from "./errors.js";
import { formatNumber, MAX_SAFE_INTEGER } from "./json.js";

const UNITS: Readonly<Record<string, number>> = { ms: 1, s: 1_000, m: 60_000, h: 3_600_000, d: 86_400_000 };
const DURATION = /^(0|[1-9][0-9]*)(ms|s|m|h|d)$/;

export interface ParseDurationOptions {
  /** Issue path for errors, e.g. `rules[2].timeout`. */
  at?: string;
  file?: string;
}

/** Milliseconds for `<integer><ms|s|m|h|d>`. Anything else throws `SpecError` (`core.duration_invalid`). */
export function parseDuration(text: string, options: ParseDurationOptions = {}): number {
  const m = typeof text === "string" ? DURATION.exec(text) : null;
  const ms = m ? Number(m[1]) * (UNITS[m[2] as string] as number) : Number.NaN;
  if (!m || !(ms <= MAX_SAFE_INTEGER)) {
    throw new SpecError(
      [
        {
          path: options.at ?? "",
          code: "duration_invalid",
          message: `expected a duration like 500ms, 30s, 5m, 4h or 7d, got ${JSON.stringify(text)}`,
          ...(options.file !== undefined ? { file: options.file } : {}),
        },
      ],
      { code: "core.duration_invalid" },
    );
  }
  return ms;
}

/** The largest exact unit: `90000` -> `90s`, `5400000` -> `90m`, `1500` -> `1500ms`. */
export function formatDuration(ms: number): string {
  for (const unit of ["d", "h", "m", "s"]) {
    const size = UNITS[unit] as number;
    if (ms !== 0 && ms % size === 0) return `${formatNumber(ms / size)}${unit}`;
  }
  return `${formatNumber(ms)}ms`;
}
