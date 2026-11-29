"""Matcher concepts: literals, operators and partial field patterns."""

# region partial-patterns
from viewportai.core import match

call = {"tool_name": "issue_refund", "args": {"order_id": "A-1001", "amount": 42.5, "reason": "Damaged on arrival"}}

print(str(match({"tool_name": "issue_refund"}, call).passed).lower())  # true
print(
    str(match({"args": {"order_id": {"regex": "^A-\\d+$"}, "amount": {"gt": 0, "lte": 100}}}, call).passed).lower()
)  # true
print(
    str(match({"args": {"reason": {"icontains": "DAMAGED"}, "note": {"exists": False}}}, call).passed).lower()
)  # true
print(str(match({"jsonpath": {"$.args.amount": {"is": "number"}}}, call).passed).lower())  # true
print(str(not match({"args": {"amount": {"lt": 10}}}, call).passed).lower())  # true: 42.5 is not below 10
# endregion partial-patterns
