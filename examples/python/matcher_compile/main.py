"""Compile a matcher once, with checks. Both regions exist in both languages; each docs tab shows one of them.

TypeScript twin: examples/ts/matcher-compile/main.ts.
"""

# region compile-typo
from viewportai.core import SpecError, compile_matcher

try:
    compile_matcher({"args": {"amount": {"lte": 100, "contans": "x"}}}, at="rules[0].when", file="policy.yaml")
except SpecError as err:
    print(err)
    # policy.yaml is invalid (1 issue)
    #   policy.yaml rules[0].when.args.amount.contans: not an operator; an object that uses operators cannot also
    #   list fields (wrap fields in `fields`). Did you mean "contains"?
# endregion compile-typo

# region compile-allowlist
try:
    compile_matcher({"judge": {"rubric": "polite"}}, operators=["equals", "regex"], at="rules[0].when")
except SpecError as err:
    print(err.issues[0].code)  # operator_not_allowed
# endregion compile-allowlist
