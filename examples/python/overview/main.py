"""The five-line tour on the docs landing page: match a tool call against a partial pattern."""

# region first-match
from viewportai.core import match

result = match(
    {"tool_name": "issue_refund", "args": {"amount": {"lte": 100}}},
    {"tool_name": "issue_refund", "args": {"order_id": "A-1001", "amount": 42.5}},
)
print(str(result.passed).lower())  # true
# endregion first-match
