/**
 * Stack-neutral tools. A Tool is a descriptor (what the model sees) plus `execute`. Middlewares are
 * `(tool) => tool`, so HITL gating and Context binding compose in any order.
 *
 * Recording is built in: a tool made with `defineTool` (or wrapped with `wrapTool`) emits exactly one `tool_call`
 * span per call when a sink is in scope, with middlewares running inside it. A gate that refuses a call still
 * leaves a recorded `tool_call` with an error, and events the gate emits get the call as their parent.
 */

import { jcs } from "./canonical.js";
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

/** Argument objects that already passed a tool's validation, so the tool body does not check them twice. */
const VALIDATED = new WeakSet<object>();
const validated = (a: unknown) => typeof a === "object" && a !== null && VALIDATED.has(a);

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
  if (typeof out === "object" && out !== null) VALIDATED.add(out);
  return out;
}

/**
 * A deep copy with every plain object and array frozen. A validator's output may hold values JSON cannot (a Date
 * from a transform); those are kept by reference, everything around them is copied and frozen.
 */
function frozenCopy(v: unknown, depth = 0): unknown {
  if (depth > 256 || typeof v !== "object" || v === null) return v;
  if (Array.isArray(v)) return Object.freeze(v.map((x) => frozenCopy(x, depth + 1)));
  if (!isPlainObject(v)) return v;
  return Object.freeze(Object.fromEntries(Object.entries(v).map(([k, x]) => [k, frozenCopy(x, depth + 1)])));
}

/**
 * Validate arguments with core's JSON Schema interpreter: the same answers and messages as Python. `own` is the
 * caller's schema (`defineTool`): one core cannot run throws now. A foreign tool's schema core cannot run (an MCP
 * tool using `unevaluatedProperties`) still gets the JSON check and the copy; its own server validates the rest.
 */
function jsonSchemaParser(name: string, schema: Record<string, unknown>, own = true): ParseArgs {
  const compiled = compileJsonSchema(schema);
  if (Array.isArray(compiled)) {
    if (!own) return parser(async (args) => jsonArgs(name, args), schema, false);
    throw new SpecError(
      compiled.map((p) => ({ path: p.path, code: "schema_invalid", message: p.message })),
      { code: "core.tool_schema_invalid", subject: `${name} input_schema` },
    );
  }
  return parser(
    async (args) => {
      const copy = jsonArgs(name, args);
      const errors = compiled.validate(copy);
      if (errors.length > 0)
        throw argsError(
          name,
          errors.map((e) => ({ path: e.path, code: "tool_args_invalid", message: e.message })),
        );
      return copy;
    },
    schema,
    true,
  );
}

/**
 * The tool body re-checks args a middleware substituted through `next(args)`. Validated ones pass straight through:
 * the very object, or a copy canonically equal to the args this call validated (a gate re-reading its grant), so a
 * transforming validator never runs twice on one call. Different args are validated as input.
 */
const guarded = (tool: Tool, parse: ParseArgs): Tool => ({
  ...tool,
  execute: async (args: unknown, context?: ToolContext) => {
    if (validated(args)) return serveOrRun(tool, args, context);
    const call = _scope.get()?.validated;
    if (call !== undefined && call.parse === parse && sameArgs(args, call.args)) return serveOrRun(tool, call.args, context);
    return serveOrRun(tool, await parse(args), context);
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
export const SPAN_ATTRIBUTES = { tool_served: "viewport.tool.served" } as const;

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

async function serveOrRun(tool: Tool, args: unknown, context: ToolContext | undefined): Promise<unknown> {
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
  // The tool's own body runs outside this call's recording, so a tool that calls itself records every call.
  return _scope.run({ ...(s ?? { sinks: [] }), recording: undefined, validated: undefined }, () => tool.execute(args, context));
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
type ParseArgs = ((args: unknown) => Promise<unknown>) & { schema?: Record<string, unknown>; checked?: boolean };
const parser = (fn: (args: unknown) => Promise<unknown>, schema: Record<string, unknown>, checked: boolean): ParseArgs =>
  Object.assign(fn, { schema, checked });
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
    const validator = std.validate;
    // The validator sees core's frozen copy, never the caller's object, and its output is what the tool runs with.
    parseArgs =
      validator && validate
        ? parser(
            async (args) => {
              const r = await validator(jsonArgs(name, args));
              if (r.issues)
                throw argsError(
                  name,
                  r.issues.map((i) => ({ path: formatPath((i.path ?? []).map(segment)), code: "tool_args_invalid", message: i.message })),
                );
              // A frozen copy: no middleware, tool server or tool body can change what was approved and recorded.
              const out = frozenCopy(r.value);
              if (typeof out === "object" && out !== null) VALIDATED.add(out);
              return out;
            },
            schema,
            true,
          )
        : parser(async (args) => jsonArgs(name, args), schema, false);
  } else {
    schema = { ...input_schema };
    parseArgs = validate ? jsonSchemaParser(name, schema) : parser(async (args) => jsonArgs(name, args), schema, false);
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
  args: A;
  context: ToolContext;
}

/** Continue to the next middleware or the tool, optionally with new args or context. */
export type ToolNext = (args?: unknown, context?: ToolContext) => Promise<unknown>;

/** Write a middleware as an interceptor: `toolMiddleware(async (call, next) => next())`. */
export function toolMiddleware(fn: (call: ToolCall, next: ToolNext) => Promise<unknown>): ToolMiddleware {
  return (tool) => ({
    ...tool,
    execute: (args: unknown, context?: ToolContext) => {
      const ctx = context ?? {};
      return fn({ tool, args, context: ctx }, (a = args, c = ctx) => tool.execute(a, c));
    },
  });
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
    const parsed = await parse(args);
    return _scope.run({ ...s, sinks: [], recording: origin, validated: { parse, args: parsed } }, () => raw.execute(parsed, context));
  }
  const clock = s?.clock ?? systemClock;
  const ids = s?.ids ?? _scope.shared().ids;
  const t0 = clock.now();
  const event: ToolCallEvent = { type: "tool_call", id: ids.next("evt"), started_at: isoTimestamp(t0), tool_name: raw.name };
  if (s?.parentId !== undefined) event.parent_id = s.parentId;
  if (s?.tenant !== undefined) event.tenant = s.tenant;
  if (context?.callId !== undefined) event.call_id = context.callId;
  const served = { served: false };
  const mark = (e: ToolCallEvent): ToolCallEvent =>
    served.served ? { ...e, attributes: { ...(e.attributes ?? {}), [SPAN_ATTRIBUTES.tool_served]: true } } : e;
  const failed = (err: unknown) => {
    _scope.deliverFinal(sinks, mark({ ...event, error: toErrorInfo(err), latency_ms: roundMs(clock.now() - t0) }));
    return err;
  };
  let input = args;
  let invalid: { error: unknown } | undefined;
  if (parse) {
    try {
      input = await parse(args);
    } catch (error) {
      invalid = { error };
    }
  }
  // Secret arguments (`writeOnly: true` in the schema) run with their real value but are recorded as markers.
  // Masking reads the validator's own schema. A rejected call, or one never fully checked, may not have the
  // schema's shape, so anything the schema does not cover is masked too.
  event.args = maskSecrets(parse?.schema ?? raw.input_schema, input, deriveRedactKey(redactionKey(), s?.tenant), {
    rejected: invalid !== undefined || parse?.checked !== true,
  });
  _scope.deliver(sinks, event, "start");
  if (invalid) throw failed(invalid.error);
  const inner = {
    ...s,
    sinks,
    parentId: event.id as string,
    recording: origin,
    served,
    ...(parse ? { validated: { parse, args: input } } : {}),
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

/** @internal */
export const _isRecorded = (tool: Tool): boolean => (tool as Recorded)[RAW] !== undefined;
