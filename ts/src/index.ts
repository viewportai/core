/**
 * @viewportai/core: the shared runtime under Viewport Evals, HITL and Context. Trajectory types and schemas, the
 * Matcher engine, errors, ids, time, canonical JSON, tools and middlewares, and the ambient event sink.
 */

export { canonicalDigest, canonicalJson, jcs, jcsDigest } from "./canonical.js";
export { formatDuration, type ParseDurationOptions, parseDuration } from "./duration.js";
export { formatIssue, SpecError, type SpecErrorOptions, type SpecIssue, ViewportError, type ViewportErrorOptions } from "./errors.js";
export { foldCase } from "./fold.js";
export type * from "./generated/types.js";
export {
  codePointLength,
  compareCodePoints,
  deepEqual,
  formatNumber,
  formatValue,
  isPlainObject,
  type JsonType,
  type JsonValue,
  jsonType,
  MAX_SAFE_INTEGER,
  parseJson,
  type StableJsonOptions,
  stableJson,
} from "./json.js";
export {
  type CompiledMatcher,
  type CompileOptions,
  compileMatcher,
  globToRegex,
  type Judge,
  type JudgeRequest,
  type JudgeSpec,
  type JudgeVerdict,
  MATCHER_OPERATORS,
  type Matcher,
  type MatcherOperator,
  type MatcherOperators,
  type MatcherType,
  type MatchFailure,
  type MatchOptions,
  type MatchResult,
  type MatchStatus,
  match,
  matchAsync,
} from "./matcher.js";
export {
  formatPath,
  type JsonPathSelector,
  joinPath,
  type PathNode,
  type PathSegment,
  parsePath,
  queryPath,
  queryPathNodes,
} from "./path.js";
export { formatRange, inRange, type Range, rangeIssues } from "./range.js";
export {
  type FinishOptions,
  type RecorderOptions,
  type Traced,
  type TraceOptions,
  type TraceOutcome,
  TrajectoryRecorder,
  trace,
  traceSettled,
} from "./recorder.js";
export { decodeRedactKey, deriveRedactKey, maskSecrets, redactionKey, redactionMarker } from "./secrets.js";
export { sha256Hex } from "./sha256.js";
export {
  currentClock,
  currentIds,
  currentSpanId,
  type EmitOptions,
  emit,
  hasSink,
  type Sink,
  type SinkLike,
  type SpanHandle,
  type SpanOptions,
  span,
  withSink,
} from "./sink.js";
export { didYouMean, editDistance } from "./suggest.js";
export { type Clock, type IdGenerator, isoTimestamp, newId, systemClock, UlidIds, type UlidIdsOptions } from "./time.js";
export {
  compose,
  type DefineToolOptions,
  defineTool,
  type FromJsonSchema,
  type JsonSchemaObject,
  SPAN_ATTRIBUTES,
  type StandardJsonSchema,
  type Tool,
  type ToolCall,
  type ToolContext,
  type ToolMiddleware,
  type ToolNext,
  type ToolServed,
  type ToolServer,
  type ToolServerCall,
  toolMiddleware,
  withToolServer,
  wrapTool,
} from "./tool.js";
export {
  type BudgetCheck,
  type BudgetKey,
  checkBudget,
  eventsOf,
  modelCalls,
  summarize,
  TRAJECTORY_SCHEMA_URL,
  type TrajectorySummary,
  toErrorInfo,
  toolCalls,
} from "./trajectory.js";
