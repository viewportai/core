"""Matcher concepts: literals, operators and partial field patterns."""

# region partial-patterns
from viewportai.core import match

call = {"tool_name": "issue_refund", "args": {"order_id": "A-1001", "amount": 42.5, "reason": "Damaged on arrival"}}

print(match({"tool_name": "issue_refund"}, call).passed)  # True
print(match({"args": {"order_id": {"regex": "^A-\\d+$"}, "amount": {"gt": 0, "lte": 100}}}, call).passed)  # True
print(match({"args": {"reason": {"icontains": "DAMAGED"}, "note": {"exists": False}}}, call).passed)  # True
print(match({"jsonpath": {"$.args.amount": {"is": "number"}}}, call).passed)  # True
print(not match({"args": {"amount": {"lt": 10}}}, call).passed)  # True: 42.5 is not below 10
# endregion partial-patterns
