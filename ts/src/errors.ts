/**
 * The Viewport error model (FOUNDATIONS section 6).
 *
 * Exceptions mean "you used it wrong" or "the world broke". Outcomes (a failed match, an over-budget run) are
 * values. Every Viewport package subclasses these, so `instanceof ViewportError` works across packages, and it
 * keeps working when a process loads two copies of core: the check is a `Symbol.for` brand, not identity.
 */

const BRAND = Symbol.for("viewportai.error");
type Branded = { [BRAND]?: readonly string[] };

const DOCS_BASE = "https://docs.getviewport.com/errors/";

export interface ViewportErrorOptions {
  cause?: unknown;
  details?: Record<string, unknown>;
}

export class ViewportError extends Error {
  /** Stable machine-readable code, `<package>.<snake_reason>`, e.g. `core.spec_invalid`. */
  readonly code: string;
  readonly details?: Record<string, unknown>;
  /** Where the code is documented. */
  readonly docsUrl: string;

  constructor(code: string, message: string, options: ViewportErrorOptions = {}) {
    super(message, options.cause === undefined ? undefined : { cause: options.cause });
    this.code = code;
    if (options.details !== undefined) this.details = options.details;
    this.docsUrl = `${DOCS_BASE}${code}`;
    Object.defineProperty(this, BRAND, { value: ["ViewportError"], enumerable: false, writable: true });
    this.name = new.target.name;
  }

  /**
   * `instanceof ViewportError` and `instanceof SpecError` check a `Symbol.for` brand, so they hold across two
   * copies of core in one process. Subclasses (`instanceof CaseLoadError`) use the normal prototype check.
   */
  static override [Symbol.hasInstance](value: unknown): boolean {
    // biome-ignore lint/complexity/noThisInStatic: `this` is the class on the right of instanceof
    // biome-ignore lint/complexity/noUselessThisAlias: typed as unknown so it compares with either class
    const self: unknown = this;
    const name = self === ViewportError ? "ViewportError" : self === SpecError ? "SpecError" : undefined;
    if (name !== undefined && typeof value === "object" && value !== null) {
      const brands = (value as Branded)[BRAND];
      if (Array.isArray(brands)) return brands.includes(name);
    }
    return Function.prototype[Symbol.hasInstance].call(self, value);
  }
}

/** One problem in an authored document: where it is and what is wrong. */
export interface SpecIssue {
  /** Dotted/bracket path inside the document, `expect.tools.calls[0].args`. Empty string for the root. */
  path: string;
  /** Stable reason code, e.g. `unknown_key`, `type`, `required`, `regex_invalid`. */
  code: string;
  /** What is wrong, for humans. */
  message: string;
  /** A did-you-mean candidate, e.g. for a misspelled key. */
  suggestion?: string;
  file?: string;
  /** 1-based. */
  line?: number;
  /** 1-based, in Unicode code points. */
  column?: number;
}

export interface SpecErrorOptions extends ViewportErrorOptions {
  /** Defaults to `core.spec_invalid`. */
  code?: string;
  /** What was being loaded, e.g. `trajectory/v1` or `evals/refund.yaml`. Used in the message. */
  subject?: string;
}

/** An authored document (a matcher, a case, a policy, YAML) is invalid. Carries every issue found. */
export class SpecError extends ViewportError {
  readonly issues: readonly SpecIssue[];

  constructor(issues: readonly SpecIssue[], options: SpecErrorOptions = {}) {
    super(options.code ?? "core.spec_invalid", formatIssues(issues, options.subject), options);
    this.issues = issues;
    (this as Branded)[BRAND] = ["ViewportError", "SpecError"];
  }
}

/** `file:line:column path: message. Did you mean "x"?` */
export function formatIssue(issue: SpecIssue): string {
  let where = "";
  if (issue.file !== undefined) {
    where = issue.file;
    if (issue.line !== undefined) where += `:${issue.line}${issue.column !== undefined ? `:${issue.column}` : ""}`;
    where += " ";
  }
  const hint = issue.suggestion !== undefined ? `. Did you mean "${issue.suggestion}"?` : "";
  return `${where}${issue.path === "" ? "(root)" : issue.path}: ${issue.message}${hint}`;
}

function formatIssues(issues: readonly SpecIssue[], subject?: string): string {
  const lines = issues.map(formatIssue);
  if (lines.length === 1 && subject === undefined) return lines[0] as string;
  const head = `${subject ?? "document"} is invalid (${issues.length} issue${issues.length === 1 ? "" : "s"})`;
  return [head, ...lines.map((l) => `  ${l}`)].join("\n");
}
