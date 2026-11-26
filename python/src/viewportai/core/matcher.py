"""``viewportai.core.matcher``: the matcher on its own module, the same exports as ``viewportai.core``. Additive in
v0.1, so moving the matcher out of the package root later is a deprecation, not a break."""

from ._matcher import (
    MATCHER_OPERATORS,
    CompiledMatcher,
    Judge,
    JudgeRequest,
    JudgeVerdict,
    Matcher,
    MatcherOperator,
    MatchFailure,
    MatchResult,
    MatchStatus,
    amatch,
    compile_matcher,
    glob_to_regex,
    match,
)

__all__ = [
    "MATCHER_OPERATORS",
    "CompiledMatcher",
    "Judge",
    "JudgeRequest",
    "JudgeVerdict",
    "MatchFailure",
    "MatchResult",
    "MatchStatus",
    "Matcher",
    "MatcherOperator",
    "amatch",
    "compile_matcher",
    "glob_to_regex",
    "match",
]
