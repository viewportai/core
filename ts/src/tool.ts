/**
 * Stack-neutral tools. A Tool is a descriptor (what the model sees) plus `execute`. Middlewares are
 * `(tool) => tool`, so HITL gating and Context binding compose in any order.
 *
 * Recording is built in: a tool made with `defineTool` (or wrapped with `wrapTool`) emits exactly one `tool_call`
 * span per call when a sink is in scope, with middlewares running inside it. A gate that refuses a call still
 * leaves a recorded `tool_call` with an error, and events the gate emits get the call as their parent.
 */

import { jcs, jcsDigest } from "./canonical.js";
import { SpecError, type SpecIssue, ViewportError } from "./errors.js";
import type { ErrorInfo, ToolCallEvent, ToolDescriptor } from "./generated/types.js";
import { formatValue, isPlainObject, typeName } from "./json.js";
import { compileJsonSchema } from "./jsonschema.js";
import { formatPath, type PathSegment } from "./path.js";
import { deriveRedactKey, maskSecrets, redactionKey } from "./secrets.js";
import { _scope, type SinkLike } from "./sink.js";
import { isoTimestamp, roundMs, systemClock } from "./time.js";
import { toErrorInfo } from "./trajectory.js";

export interface ToolContext {
  /** The provider's tool call id. Adapters set it; it is recorded as `call_id`. */
  callId?: string;
  signal?: AbortSignal;
  /** Record this call here instead of the ambient scope. */
  sink?: SinkLike;
  /** Free-form data from the adapter or caller. */
  attributes?: Record<string, unknown>;
}

// biome-ignore lint/suspicious/noExplicitAny: the default argument type of a tool is any JSON object
export interface Tool<Args = any, Result = unknown> extends ToolDescriptor {
  execute(args: Args, context?: ToolContext): Promise<Result>;
}

// biome-ignore lint/suspicious/noExplicitAny: middlewares are generic over every tool
export type ToolMiddleware = (tool: Tool<any, any>) => Tool<any, any>;

// ---------------------------------------------------------------- input_schema inference

/** A JSON Schema written inline. With `defineTool`, its properties type the `execute` arguments. */
export type JsonSchemaObject = { readonly [key: string]: unknown };

type Simplify<T> = { [K in keyof T]: T[K] } & {};

/** The TypeScript type of a JSON Schema (object, array, primitives, enum, const). Unknown shapes give `unknown`. */
export type FromJsonSchema<S> = S extends { readonly const: infer C }
  ? C
  : S extends { readonly enum: readonly (infer E)[] }
    ? E
    : S extends { readonly type: "string" }
      ? string
      : S extends { readonly type: "number" | "integer" }
        ? number
        : S extends { readonly type: "boolean" }
          ? boolean
          : S extends { readonly type: "null" }
            ? null
            : S extends { readonly type: "array"; readonly items: infer I }
              ? FromJsonSchema<I>[]
              : S extends { readonly type: "array" }
                ? unknown[]
                : S extends { readonly type: "object"; readonly properties: infer P }
                  ? ObjectFrom<P, S extends { readonly required: readonly (infer R)[] } ? R : never>
                  : S extends { readonly type: "object" }
                    ? Record<string, unknown>
                    : unknown;

type ObjectFrom<P, R> = Simplify<
  { -readonly [K in keyof P as K extends R ? K : never]: FromJsonSchema<P[K]> } & {
    -readonly [K in keyof P as K extends R ? never : K]?: FromJsonSchema<P[K]>;
  }
>;

/** Standard Schema (zod, valibot, arktype) with Standard JSON Schema support (`@standard-schema/spec` 1.1). */
export interface StandardJsonSchema<Input = unknown, Output = Input> {
  readonly "~standard": {
    readonly version: 1;
    readonly vendor: string;
    readonly types?: { readonly input: Input; readonly output: Output } | undefined;
    readonly jsonSchema: { readonly input: (options: { readonly target: string }) => Record<string, unknown> };
    readonly validate?: (value: unknown) => StandardResult<Output> | Promise<StandardResult<Output>>;
  };
}
type StandardResult<O> =
  | { readonly value: O; readonly issues?: undefined }
  | {
      readonly issues: ReadonlyArray<{
        readonly message: string;
        readonly path?: ReadonlyArray<PropertyKey | { readonly key: PropertyKey }>;
      }>;
    };

type ArgsOf<S> = S extends StandardJsonSchema<unknown, infer O> ? O : FromJsonSchema<S>;
type InputOf<S> = S extends StandardJsonSchema<infer I, unknown> ? I : FromJsonSchema<S>;

export interface DefineToolOptions<S, R> extends Omit<ToolDescriptor, "input_schema"> {
  /**
   * JSON Schema for the arguments (its properties type `execute`), or a Standard Schema such as zod. A JSON Schema
   * is compiled with core's interpreter when the tool is defined (an invalid one throws `core.tool_schema_invalid`)
   * and every call's arguments are validated against it, so the types `execute` sees are true at runtime. A
   * Standard Schema is converted with `~standard.jsonSchema.input({ target: "draft-2020-12" })` for the
   * descriptor, and when it can validate, arguments are validated (and transformed) before `execute` runs.
   */
  input_schema: S;
  execute: (args: ArgsOf<S>, context: ToolContext) => R | Promise<R>;
  /**
   * `false` records and copies arguments but does not check them against `input_schema`, for a tool that turns
   * bad arguments into a readable result itself (`not_found` with a hint). `execute` then gets whatever the model
   * sent, so its `args` type is a hope, not a guarantee. Kept by later `wrapTool` calls. Default `true`.
   */
  validate?: boolean;
}

const argsError = (name: string, issues: SpecIssue[]) =>
  new SpecError(issues, { code: "core.tool_args_invalid", subject: `${name} arguments` });

/**
 * A frozen deep copy of JSON data. Anything JSON cannot hold (NaN, Infinity, class instances, Maps, Dates,
 * functions) is an issue, not kept by reference: a gate must check exactly what the tool gets, and a caller must
 * not be able to change it while the gate awaits an approval.
 */
function jsonArgs(name: string, v: unknown): unknown {
  const issues: SpecIssue[] = [];
  const copy = (x: unknown, at: PathSegment[]): unknown => {
    if (x === null || typeof x === "string" || typeof x === "boolean" || (typeof x === "number" && Number.isFinite(x))) return x;
    if (Array.isArray(x)) return Object.freeze(x.map((y, i) => copy(y, [...at, i])));
    // fromEntries defines own properties, so a `__proto__` key stays data.
    if (isPlainObject(x) && [Object.prototype, null].includes(Object.getPrototypeOf(x)))
      return Object.freeze(
        Object.fromEntries(
          Object.entries(x)
            .filter((e) => e[1] !== undefined)
            .map(([k, y]) => [k, copy(y, [...at, k])]),
        ),
      );
    issues.push({ path: formatPath(at), code: "tool_args_invalid", message: `${typeof x === "number" ? x : typeName(x)} is not JSON` });
  };
  const out = copy(v, []);
  if (issues.length > 0) throw argsError(name, issues);
  return out;
}

/** A deep, frozen clone of a schema: what a validator and masking read, out of reach of in-place edits. */
function sealed(schema: Record<string, unknown>): Record<string, unknown> {
  const freeze = (v: unknown): unknown => {
    if (typeof v === "object" && v !== null) for (const x of Object.values(v)) freeze(x);
    return Object.freeze(v);
  };
  return freeze(structuredClone(schema)) as Record<string, unknown>;
}

const WITHHELD = "invalid value (message withheld: the value sits at a secret position)";

/** Steps of an issue path (`a.b[0]["c d"]`). */
function issueSteps(path: string): PathSegment[] {
  const out: PathSegment[] = [];
  for (const m of path.matchAll(/\[(\d+)\]|\[("(?:[^"\\]|\\.)*")\]|\.?([^.[]+)/g))
    out.push(m[1] !== undefined ? Number(m[1]) : m[2] !== undefined ? (JSON.parse(m[2]) as string) : (m[3] as string));
  return out;
}

/**
 * `issues` with the message of every issue at a masked position replaced, so a validator that echoes its input
 * never puts a secret into an error or the trajectory.
 */
function withhold(issues: SpecIssue[], schema: Record<string, unknown>, args: unknown): SpecIssue[] {
  let masked: unknown;
  try {
    masked = maskSecrets(schema, args, "viewport-withhold-check-key-0000", { rejected: true });
  } catch {
    return issues.map((i) => ({ ...i, message: WITHHELD }));
  }
  const isMarker = (v: unknown) => typeof v === "string" && v.startsWith("[redacted hmac:");
  return issues.map((issue) => {
    let node = masked;
    if (isMarker(node)) return { ...issue, message: WITHHELD };
    for (const step of issueSteps(issue.path)) {
      node = typeof node === "object" && node !== null ? (node as Record<string | number, unknown>)[step] : undefined;
      if (isMarker(node)) return { ...issue, message: WITHHELD };
    }
    return issue;
  });
}

/** Validation changed the view: name the top-level keys that differ. */
function unstable(name: string, view: unknown, again: unknown): SpecError {
  const a = isPlainObject(view) ? view : {};
  const b = isPlainObject(again) ? again : {};
  const keys = [...new Set([...Object.keys(a), ...Object.keys(b)])].sort().filter((k) => !sameArgs(a[k], b[k]));
  return new SpecError(
    (keys.length > 0 ? keys : [""]).map((path) => ({
      path,
      code: "tool_args_unstable",
      message:
        "validating the approved value again gives a different value (a transform that is not idempotent); use a validator whose output validates back to itself",
    })),
    { code: "core.tool_args_unstable", subject: `${name} arguments` },
  );
}

/**
 * Validate arguments with core's JSON Schema interpreter: the same answers and messages as Python. `own` is the
 * caller's schema (`defineTool`): one core cannot run throws now. A foreign tool's schema core cannot run (an MCP
 * tool using `unevaluatedProperties`) still gets the JSON check and the copy; its own server validates the rest.
 */
function jsonSchemaParser(name: string, input: Record<string, unknown>, own = true): ParseArgs {
  // A private, frozen clone: changing the tool's input_schema in place cannot switch validation or masking off.
  const schema = sealed(input);
  const compiled = compileJsonSchema(schema);
  if (Array.isArray(compiled)) {
    if (!own) return syncParser((args) => jsonArgs(name, args), schema, false);
    throw new SpecError(
      compiled.map((p) => ({ path: p.path, code: "schema_invalid", message: p.message })),
      { code: "core.tool_schema_invalid", subject: `${name} input_schema` },
    );
  }
  return syncParser(
    (args) => {
      const copy = jsonArgs(name, args);
      const errors = compiled.validate(copy);
      if (errors.length > 0)
        throw argsError(
          name,
          withhold(
            errors.map((e) => ({ path: e.path, code: "tool_args_invalid", message: e.message })),
            schema,
            copy,
          ),
        );
      return copy;
    },
    schema,
    true,
  );
}

/**
 * What you approve is what runs: the tool body runs only on a fresh parse of the frozen view this call approved, on
 * every attempt, so a body that mutates its arguments never changes what a retry runs with. Args that are not the
 * approved view (substituted without `next`) are validated into a view first; unvalidated args never run. A tool
 * server is asked with the view itself.
 */
const guarded = (tool: Tool, parse: ParseArgs): Tool => ({
  ...tool,
  execute: async (args: unknown, context?: ToolContext) => {
    const call = _scope.get()?.validated;
    const approved = call !== undefined && call.parse === parse && (args === call.args || sameArgs(args, call.args));
    // A synchronous validator (JSON Schema) runs without a promise, so the body starts after as many microtasks as a
    // tool with no validation: hosts that interleave several calls see the same order.
    const view = approved ? call.args : parse.sync ? parse.sync(args) : await parse(args);
    return serveOrRun(tool, view, () => (parse.sync ? parse.sync(view) : parse(view)), context);
  },
});

/** The call a tool server answers: the validated arguments, where the tool body would run. */
export interface ToolServerCall {
  tool_name: string;
  args: unknown;
  call_id?: string;
  tenant?: string;
}

/** What a tool server answers: a result, an error recorded verbatim, or `undefined` / `null` to run the tool. */
export type ToolServed = { result: unknown } | { error: ErrorInfo };
export type ToolServer = (call: ToolServerCall) => ToolServed | undefined | null | Promise<ToolServed | undefined | null>;

/** Pinned span attribute keys, identical in Python (`SPAN_ATTRIBUTES`). */
export const SPAN_ATTRIBUTES = {
  tool_served: "viewport.tool.served",
  args_requested_digest: "viewport.args.requested_digest",
  args_substituted_by: "viewport.args.substituted_by",
} as const;

let warnedServer = false;
const underTest = () => {
  const env = typeof process === "object" ? process.env : undefined;
  return env !== undefined && (env.VITEST !== undefined || env.JEST_WORKER_ID !== undefined || env.NODE_ENV === "test");
};

/**
 * Serve tool results instead of running tools inside `fn` (Evals replay serves what production recorded). The server
 * is asked where the tool body would run: after argument validation, inside every middleware and the recording span,
 * so gates still decide first and a served call records as an ordinary `tool_call`, plus the span attribute
 * `viewport.tool.served`. The innermost server answers; `undefined` or `null` runs the tool, and any answer other
 * than `{ result }` or `{ error: { type, message } }` is `core.tool_server_invalid`. Outside a test runner the first
 * use warns once, since it replaces real tools; `{ warn: false }` acknowledges it.
 */
export function withToolServer<T>(server: ToolServer, fn: () => T, options: { warn?: boolean } = {}): T {
  if (options.warn !== false && !warnedServer && !underTest()) {
    warnedServer = true;
    console.warn("viewport: a tool server is answering tool calls instead of running the tools (withToolServer)");
  }
  return _scope.run({ ...(_scope.get() ?? { sinks: [] }), toolServer: server }, fn);
}

/**
 * A tool server's answer, checked: exactly `{ result }` or `{ error: { type, message } }` with string `type` and
 * `message`. Anything else is `core.tool_server_invalid`, so a typo in a replay fixture never passes as an empty
 * success.
 */
function checkServed(answer: unknown, name: string): ToolServed {
  const keys = isPlainObject(answer) ? Object.keys(answer) : [];
  if (keys.length === 1 && keys[0] === "result") return answer as ToolServed;
  const error = keys.length === 1 && keys[0] === "error" ? (answer as { error: unknown }).error : undefined;
  if (isPlainObject(error) && typeof error.type === "string" && typeof error.message === "string")
    return { error: { type: error.type, message: error.message } };
  throw new ViewportError(
    "core.tool_server_invalid",
    `the tool server answered ${name} with ${formatValue(answer)}; answer { result } or { error: { type, message } }, or nothing to run the tool`,
  );
}

async function serveOrRun(tool: Tool, args: unknown, fresh: () => unknown, context: ToolContext | undefined): Promise<unknown> {
  const s = _scope.get();
  const server = s?.toolServer as ToolServer | undefined;
  if (server !== undefined) {
    const served = await server({
      tool_name: tool.name,
      args,
      ...(context?.callId !== undefined ? { call_id: context.callId } : {}),
      ...(s?.tenant !== undefined ? { tenant: s.tenant } : {}),
    });
    if (served !== undefined && served !== null) {
      const answer = checkServed(served, tool.name);
      if (s?.served !== undefined) s.served.served = true;
      if ("error" in answer) throw new ViewportError(answer.error.type, answer.error.message);
      return answer.result;
    }
  }
  // The tool's own body runs on a fresh parse of the view, outside this call's recording, so a tool that calls itself
  // records every call.
  const made = fresh();
  const body = made instanceof Promise ? await made : made;
  return _scope.run({ ...(s ?? { sinks: [] }), recording: undefined, validated: undefined }, () => tool.execute(body, context));
}

function sameArgs(a: unknown, b: unknown): boolean {
  try {
    return jcs(a) === jcs(b);
  } catch {
    return false;
  }
}

/** A Standard Schema issue path step as a core path segment: numbers stay indexes, everything else is a key. */
function segment(p: PropertyKey | { readonly key: PropertyKey }): PathSegment {
  const key = typeof p === "object" ? p.key : p;
  return typeof key === "number" ? key : String(key);
}

/** The unrecorded tool under a recorded one, for re-wrapping. Not enumerable, so spreads do not copy it. */
const RAW = Symbol.for("viewportai.tool.raw");
/** The identity a call is recorded under. Enumerable, so a plain middleware's `{ ...tool }` keeps it. */
const ORIGIN = Symbol.for("viewportai.tool.origin");
/** The argument validator, run once per call before any middleware. Enumerable, like ORIGIN. */
const PARSE = Symbol.for("viewportai.tool.parse");

/**
 * A tool's argument validator. `schema` is the schema it validates against, which is what secret masking reads (a
 * middleware replacing `input_schema` never switches masking off); `checked: false` means the arguments are not
 * fully checked (`validate: false`, a foreign schema core cannot run), so they are masked as if rejected.
 */
type ParseArgs = ((args: unknown) => Promise<unknown>) & {
  schema?: Record<string, unknown>;
  checked?: boolean;
  /** The same validation without a promise, when it is synchronous (JSON Schema tools): no extra microtasks. */
  sync?: (args: unknown) => unknown;
};
const parser = (fn: (args: unknown) => Promise<unknown>, schema: Record<string, unknown>, checked: boolean): ParseArgs =>
  Object.assign(fn, { schema, checked });
const syncParser = (fn: (args: unknown) => unknown, schema: Record<string, unknown>, checked: boolean): ParseArgs =>
  Object.assign(async (args: unknown) => fn(args), { schema, checked, sync: fn });
type Recorded = Tool & { readonly [RAW]?: Tool; readonly [ORIGIN]?: object; readonly [PARSE]?: ParseArgs };

const isStandard = (s: unknown): s is StandardJsonSchema =>
  typeof s === "object" &&
  s !== null &&
  "~standard" in s &&
  typeof (s as StandardJsonSchema)["~standard"]?.jsonSchema?.input === "function";

/** Define a recorded tool. Arguments are typed from `input_schema`. */
export function defineTool<const S extends JsonSchemaObject | StandardJsonSchema, R>(
  options: DefineToolOptions<S, R>,
): Tool<InputOf<S>, Awaited<R>> {
  const { execute, input_schema, validate = true, ...descriptor } = options;
  const name = options.name;
  let schema: Record<string, unknown>;
  let parseArgs: ParseArgs;
  if (isStandard(input_schema)) {
    const std = input_schema["~standard"];
    schema = std.jsonSchema.input({ target: "draft-2020-12" });
    const own = sealed(schema);
    const validator = std.validate;
    // The validator sees core's frozen copy, never the caller's object. Its output must be JSON (the view gates
    // approve and the trajectory records) and validate back to itself, since the tool body re-parses the view.
    const run = async (input: unknown) => {
      const r = await (validator as NonNullable<typeof validator>)(input);
      if (r.issues)
        throw argsError(
          name,
          withhold(
            r.issues.map((i) => ({ path: formatPath((i.path ?? []).map(segment)), code: "tool_args_invalid", message: i.message })),
            own,
            input,
          ),
        );
      return jsonArgs(name, r.value);
    };
    parseArgs =
      validator && validate
        ? parser(
            async (args) => {
              const view = await run(jsonArgs(name, args));
              const again = await run(view);
              if (!sameArgs(again, view)) throw unstable(name, view, again);
              return view;
            },
            own,
            true,
          )
        : syncParser((args) => jsonArgs(name, args), own, false);
  } else {
    schema = structuredClone(input_schema) as Record<string, unknown>;
    parseArgs = validate ? jsonSchemaParser(name, schema) : syncParser((args) => jsonArgs(name, args), sealed(schema), false);
  }
  // Arguments reach `execute` already validated: the recording layer runs `parseArgs` before any middleware.
  const raw: Tool = guarded(
    {
      ...descriptor,
      input_schema: schema,
      execute: async (args: unknown, context?: ToolContext) => execute(args as ArgsOf<S>, context ?? {}),
    },
    parseArgs,
  );
  return recorded(raw, raw, parseArgs) as Tool<InputOf<S>, Awaited<R>>;
}

/** Apply middlewares, first one outermost (it sees the call first): `compose(a, b)(t)` is `a(b(t))`. */
export function compose(...middlewares: ToolMiddleware[]): ToolMiddleware {
  return (tool) => middlewares.reduceRight<Tool>((t, mw) => mw(t), tool);
}

/**
 * Apply middlewares inside the tool's recording span and return a recorded tool. Works on any Tool, including
 * foreign ones from adapters. Wrapping again adds the new middlewares around the existing ones, still inside
 * the one recording span; nothing is recorded twice.
 */
export function wrapTool<A, R>(tool: Tool<A, R>, ...middlewares: ToolMiddleware[]): Tool<A, R> {
  const t = tool as Recorded;
  let raw = t[RAW] ?? t;
  let parse = t[PARSE];
  if (parse === undefined) {
    // A foreign tool (from an adapter) gets the validation `defineTool` gives: gates never see unchecked args.
    parse = jsonSchemaParser(raw.name, (raw.input_schema ?? {}) as Record<string, unknown>, false);
    raw = guarded(raw, parse);
  }
  return recorded(compose(...middlewares)(raw), t[ORIGIN] ?? t, parse) as Tool<A, R>;
}

/** The call a `toolMiddleware` sees. */
export interface ToolCall<A = unknown> {
  tool: Tool;
  /** The frozen view this call validated (or a substituted view): what gates approve and the trajectory records. */
  args: A;
  context: ToolContext;
  /**
   * `args` validated into a fresh frozen view, exactly as this call's own arguments were: what to compare (by JCS
   * digest) with an approved grant before running it. Rejects with `core.tool_args_invalid` when invalid and
   * `core.tool_args_unstable` when validating the view again would change it. Pass the view to `next`.
   */
  revalidate(args: unknown): Promise<unknown>;
}

/** Continue to the next middleware or the tool, optionally with new args or context. */
export type ToolNext = (args?: unknown, context?: ToolContext) => Promise<unknown>;

/** Write a middleware as an interceptor: `toolMiddleware(async (call, next) => next())`. */
export function toolMiddleware(fn: (call: ToolCall, next: ToolNext) => Promise<unknown>): ToolMiddleware {
  const by = fn.name || "middleware";
  return (tool) => ({
    ...tool,
    execute: (args: unknown, context?: ToolContext) => {
      const ctx = context ?? {};
      const revalidate = async (a: unknown) => {
        const parse = _scope.get()?.validated?.parse as ParseArgs | undefined;
        return parse ? parse(a) : jsonArgs(tool.name, a);
      };
      return fn({ tool, args, context: ctx, revalidate }, (a = args, c = ctx) =>
        a === args ? tool.execute(a, c) : substitute(tool, a, c, by),
      );
    },
  });
}

/**
 * `next(args)` with different args: validated into a fresh frozen view (never run unvalidated), recorded as the args
 * that ran (with a digest of the requested ones and the substituting middleware), and passed inward as the call's
 * view, so inner gates and the body see it and every attempt re-parses it.
 */
async function substitute(tool: Tool, args: unknown, context: ToolContext, by: string): Promise<unknown> {
  const call = _scope.get()?.validated;
  if (call === undefined) return tool.execute(args, context);
  const view = await (call.parse as ParseArgs)(args);
  call.substituted = { view, by };
  const before = call.args;
  call.args = view;
  try {
    return await tool.execute(view, context);
  } finally {
    call.args = before;
  }
}

function recorded(raw: Tool, origin: object, parse: ParseArgs | undefined): Tool {
  const tool: Recorded = {
    ...raw,
    [ORIGIN]: origin,
    [PARSE]: parse,
    execute: (args: unknown, context?: ToolContext) => record(raw, origin, parse, args, context),
  };
  Object.defineProperty(tool, RAW, { value: raw, enumerable: false });
  return tool;
}

/**
 * One recorded call: validate the arguments, then run the middlewares and the tool inside a `tool_call` span.
 * Validation comes first so middlewares, the recorded `args` and `execute` all see the validated value; an
 * invalid call is still recorded, with the validation error.
 */
async function record(
  raw: Tool,
  origin: object,
  parse: ParseArgs | undefined,
  args: unknown,
  context: ToolContext | undefined,
): Promise<unknown> {
  const s = _scope.get();
  // An outer layer of this same tool is already recording (and validated) this call.
  if (s?.recording === origin && !context?.sink) return raw.execute(args, context);
  const sinks = context?.sink ? [_scope.toSink(context.sink)] : (s?.sinks ?? []);
  if (sinks.length === 0) {
    if (!parse) return raw.execute(args, context);
    const view = parse.sync ? parse.sync(args) : await parse(args);
    return _scope.run({ ...s, sinks: [], recording: origin, validated: { parse, args: view } }, () => raw.execute(view, context));
  }
  const clock = s?.clock ?? systemClock;
  const ids = s?.ids ?? _scope.shared().ids;
  const t0 = clock.now();
  const event: ToolCallEvent = { type: "tool_call", id: ids.next("evt"), started_at: isoTimestamp(t0), tool_name: raw.name };
  if (s?.parentId !== undefined) event.parent_id = s.parentId;
  if (s?.tenant !== undefined) event.tenant = s.tenant;
  if (context?.callId !== undefined) event.call_id = context.callId;
  const served = { served: false };
  const key = deriveRedactKey(redactionKey(), s?.tenant);
  const schema = parse?.schema ?? raw.input_schema;
  const holder: { parse: object; args: unknown; substituted?: { view: unknown; by: string } } | undefined = parse
    ? { parse, args: undefined }
    : undefined;
  // Arguments a middleware substituted through next(args) are what ran: record them, plus a digest of what was
  // requested and the middleware that substituted.
  const mark = (e: ToolCallEvent): ToolCallEvent => {
    let out = served.served ? { ...e, attributes: { ...(e.attributes ?? {}), [SPAN_ATTRIBUTES.tool_served]: true } } : e;
    if (holder?.substituted !== undefined)
      out = {
        ...out,
        args: maskSecrets(schema, holder.substituted.view, key, { rejected: parse?.checked !== true }),
        attributes: {
          ...(out.attributes ?? {}),
          [SPAN_ATTRIBUTES.args_requested_digest]: digestOf(e.args),
          [SPAN_ATTRIBUTES.args_substituted_by]: holder.substituted.by,
        },
      };
    return out;
  };
  const failed = (err: unknown) => {
    _scope.deliverFinal(sinks, mark({ ...event, error: toErrorInfo(err), latency_ms: roundMs(clock.now() - t0) }));
    return err;
  };
  let input = args;
  let invalid: { error: unknown } | undefined;
  if (parse) {
    try {
      input = parse.sync ? parse.sync(args) : await parse(args);
    } catch (error) {
      invalid = { error };
    }
  }
  // Secret arguments (`writeOnly: true` in the schema) run with their real value but are recorded as markers.
  // Masking reads the validator's own schema. A rejected call, or one never fully checked, may not have the
  // schema's shape, so anything the schema does not cover is masked too.
  event.args = maskSecrets(schema, input, key, { rejected: invalid !== undefined || parse?.checked !== true });
  _scope.deliver(sinks, event, "start");
  if (invalid) throw failed(invalid.error);
  const inner = {
    ...s,
    sinks,
    parentId: event.id as string,
    recording: origin,
    served,
    ...(holder ? { validated: Object.assign(holder, { args: input }) } : {}),
  };
  let result: unknown;
  try {
    result = await _scope.run(inner, () => raw.execute(input, context));
  } catch (err) {
    throw failed(err);
  }
  _scope.deliverFinal(sinks, mark({ ...event, result, latency_ms: roundMs(clock.now() - t0) }));
  return result;
}

function digestOf(v: unknown): string {
  try {
    return jcsDigest(v);
  } catch {
    return jcsDigest(String(v));
  }
}

/** @internal */
export const _isRecorded = (tool: Tool): boolean => (tool as Recorded)[RAW] !== undefined;
