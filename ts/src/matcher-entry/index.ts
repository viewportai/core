/**
 * `@viewportai/core/matcher`: the matcher on its own subpath, the same exports as the root entry. Additive in v0.1, so
 * moving the matcher out of the root later is a deprecation, not a break.
 */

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
} from "../matcher.js";
