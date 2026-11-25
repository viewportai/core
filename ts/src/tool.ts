/**
 * Stack-neutral tools. A Tool is a descriptor (what the model sees) plus `execute`. Middlewares are
 * `(tool) => tool`, so HITL gating and Context binding compose in any order.
 *
 * Recording is built in: a tool made with `defineTool` (or wrapped with `wrapTool`) emits exactly one `tool_call`
 * span per call when a sink is in scope, with middlewares running inside it. A gate that refuses a call still
 * leaves a recorded `tool_call` with an error, and events the gate emits get the call as their parent.
 */

import { SpecError } from "./errors.js";
import type { ToolCallEvent, ToolDescriptor } from "./generated/types.js";
import { isPlainObject } from "./json.js";
import { compileJsonSchema } from "./jsonschema.js";
import { formatPath, type PathSegment } from "./path.js";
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

/** Validate arguments with core's JSON Schema interpreter: the same answers and messages as Python. */
function jsonSchemaParser(name: string, schema: Record<string, unknown>): ParseArgs {
  const compiled = compileJsonSchema(schema);
  if (Array.isArray(compiled))
    throw new SpecError(
      compiled.map((p) => ({ path: p.path, code: "schema_invalid", message: p.message })),
      { code: "core.tool_schema_invalid", subject: `${name} input_schema` },
    );
  return async (args) => {
    // Copy first, then validate and freeze the copy: a caller mutating its object while a gate awaits an approval
    // cannot change what the tool runs with or what the trajectory records.
    const own = frozenCopy(args);
    const errors = compiled.validate(own);
    if (errors.length > 0)
      throw new SpecError(
        errors.map((e) => ({ path: e.path, code: "tool_args_invalid", message: e.message })),
        { code: "core.tool_args_invalid", subject: `${name} arguments` },
      );
    return own;
  };
}

/** A deep copy of plain data, frozen; anything else (class instances, functions) is kept as is. */
function frozenCopy(v: unknown): unknown {
  if (Array.isArray(v)) return Object.freeze(v.map(frozenCopy));
  // fromEntries defines own properties, so a `__proto__` key stays data.
  if (isPlainObject(v) && [Object.prototype, null].includes(Object.getPrototypeOf(v)))
    return Object.freeze(Object.fromEntries(Object.entries(v).map(([k, x]) => [k, frozenCopy(x)])));
  return v;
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

type ParseArgs = (args: unknown) => Promise<unknown>;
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
  let schema: Record<string, unknown>;
  let parseArgs: ParseArgs | undefined;
  if (!validate) {
    schema = isStandard(input_schema) ? input_schema["~standard"].jsonSchema.input({ target: "draft-2020-12" }) : { ...input_schema };
    parseArgs = async (args) => frozenCopy(args);
  } else if (isStandard(input_schema)) {
    const std = input_schema["~standard"];
    schema = std.jsonSchema.input({ target: "draft-2020-12" });
    const validator = std.validate;
    if (validator) {
      parseArgs = async (args) => {
        const r = await validator(args);
        if (r.issues) {
          throw new SpecError(
            r.issues.map((i) => ({
              path: formatPath((i.path ?? []).map(segment)),
              code: "tool_args_invalid",
              message: i.message,
            })),
            { code: "core.tool_args_invalid", subject: `${options.name} arguments` },
          );
        }
        return r.value;
      };
    }
  } else {
    schema = { ...input_schema };
    parseArgs = jsonSchemaParser(options.name, schema);
  }
  // Arguments reach `execute` already validated: the recording layer runs `parseArgs` before any middleware.
  const raw: Tool = {
    ...descriptor,
    input_schema: schema,
    execute: async (args: unknown, context?: ToolContext) => execute(args as ArgsOf<S>, context ?? {}),
  };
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
  const raw = t[RAW] ?? t;
  // A foreign tool (from an adapter) gets the same validation `defineTool` gives: gates must never see unchecked args.
  const parse = t[PARSE] ?? (t[RAW] === undefined ? jsonSchemaParser(raw.name, raw.input_schema as Record<string, unknown>) : undefined);
  return recorded(compose(...middlewares)(raw), t[ORIGIN] ?? raw, parse) as Tool<A, R>;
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
    return _scope.run({ ...s, sinks: [], recording: origin }, () => raw.execute(parsed, context));
  }
  const clock = s?.clock ?? systemClock;
  const ids = s?.ids ?? _scope.shared().ids;
  const t0 = clock.now();
  const event: ToolCallEvent = { type: "tool_call", id: ids.next("evt"), started_at: isoTimestamp(t0), tool_name: raw.name };
  if (s?.parentId !== undefined) event.parent_id = s.parentId;
  if (context?.callId !== undefined) event.call_id = context.callId;
  const failed = (err: unknown) => {
    _scope.deliverFinal(sinks, { ...event, error: toErrorInfo(err), latency_ms: roundMs(clock.now() - t0) });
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
  event.args = input;
  _scope.deliver(sinks, event, "start");
  if (invalid) throw failed(invalid.error);
  const inner = { ...s, sinks, parentId: event.id as string, recording: origin };
  let result: unknown;
  try {
    result = await _scope.run(inner, () => raw.execute(input, context));
  } catch (err) {
    throw failed(err);
  }
  _scope.deliverFinal(sinks, { ...event, result, latency_ms: roundMs(clock.now() - t0) });
  return result;
}

/** @internal */
export const _isRecorded = (tool: Tool): boolean => (tool as Recorded)[RAW] !== undefined;
