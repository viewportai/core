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
   * JSON Schema for the arguments (its properties type `execute`), or a Standard Schema such as zod. A Standard
   * Schema is converted with `~standard.jsonSchema.input({ target: "draft-2020-12" })` for the descriptor, and when
   * it can validate, arguments are validated (and transformed) before `execute` runs.
   */
  input_schema: S;
  execute: (args: ArgsOf<S>, context: ToolContext) => R | Promise<R>;
}

const RAW = Symbol.for("viewportai.tool.raw");
type Recorded = Tool & { readonly [RAW]?: Tool };

const isStandard = (s: unknown): s is StandardJsonSchema =>
  typeof s === "object" &&
  s !== null &&
  "~standard" in s &&
  typeof (s as StandardJsonSchema)["~standard"]?.jsonSchema?.input === "function";

/** Define a recorded tool. Arguments are typed from `input_schema`. */
export function defineTool<const S extends JsonSchemaObject | StandardJsonSchema, R>(
  options: DefineToolOptions<S, R>,
): Tool<InputOf<S>, Awaited<R>> {
  const { execute, input_schema, ...descriptor } = options;
  let schema: Record<string, unknown>;
  let parseArgs: ((args: unknown) => Promise<unknown>) | undefined;
  if (isStandard(input_schema)) {
    const std = input_schema["~standard"];
    schema = std.jsonSchema.input({ target: "draft-2020-12" });
    const validator = std.validate;
    if (validator) {
      parseArgs = async (args) => {
        const r = await validator(args);
        if (r.issues) {
          throw new SpecError(
            r.issues.map((i) => ({
              path: (i.path ?? []).map((p) => (typeof p === "object" ? String(p.key) : String(p))).join("."),
              code: "tool_args_invalid",
              message: i.message,
            })),
            { code: "core.tool_args_invalid", subject: `${options.name} arguments` },
          );
        }
        return r.value;
      };
    }
  } else schema = { ...input_schema };
  const raw: Tool = {
    ...descriptor,
    input_schema: schema,
    execute: async (args: unknown, context?: ToolContext) =>
      execute((parseArgs ? await parseArgs(args) : args) as ArgsOf<S>, context ?? {}),
  };
  return recorded(raw) as Tool<InputOf<S>, Awaited<R>>;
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
  const raw = (tool as Recorded)[RAW] ?? tool;
  return recorded(compose(...middlewares)(raw)) as Tool<A, R>;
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

function recorded(raw: Tool): Tool {
  const tool: Tool = {
    ...raw,
    execute: (args: unknown, context?: ToolContext) => record(raw, args, context),
  };
  Object.defineProperty(tool, RAW, { value: raw, enumerable: false });
  return tool;
}

async function record(raw: Tool, args: unknown, context: ToolContext | undefined): Promise<unknown> {
  const s = _scope.get();
  const sinks = context?.sink ? [_scope.toSink(context.sink)] : (s?.sinks ?? []);
  if (sinks.length === 0 || (s?.recording === raw.name && !context?.sink)) return raw.execute(args, context);
  const clock = s?.clock ?? systemClock;
  const ids = s?.ids ?? _scope.shared().ids;
  const t0 = clock.now();
  const event: ToolCallEvent = { type: "tool_call", id: ids.next("evt"), started_at: isoTimestamp(t0), tool_name: raw.name };
  if (s?.parentId !== undefined) event.parent_id = s.parentId;
  if (context?.callId !== undefined) event.call_id = context.callId;
  event.args = args;
  _scope.deliver(sinks, event, "start");
  const inner = { ...s, sinks, parentId: event.id as string, recording: raw.name };
  try {
    const result = await _scope.run(inner, () => raw.execute(args, context));
    _scope.deliver(sinks, { ...event, result, latency_ms: roundMs(clock.now() - t0) }, "emit");
    return result;
  } catch (err) {
    _scope.deliver(sinks, { ...event, error: toErrorInfo(err), latency_ms: roundMs(clock.now() - t0) }, "emit");
    throw err;
  }
}

/** @internal */
export const _isRecorded = (tool: Tool): boolean => (tool as Recorded)[RAW] !== undefined;
