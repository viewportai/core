"""Under pytest, a `MatchResult` is truthy only when it passes, so a plain `assert match(spec, value)` fails readably.

TypeScript twin: examples/ts/testing-matchers/main.ts (the vitest `toMatchSpec` matcher).
"""

# region pytest-matcher
from viewportai.core import match

result = match({"amount": {"lte": 100}}, {"amount": 42.5})
# In a pytest test: assert result (truthy only when it passes; a failure shows the message)
print(str(result.passed).lower())  # true
# endregion pytest-matcher
