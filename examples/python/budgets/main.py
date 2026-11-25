"""Budgets limit resources; ranges constrain counts."""

# region budgets
from viewportai.core import check_budget, format_range, in_range, stable_json

checks = check_budget({"tokens": 1000, "cost_usd": 0.01}, {"tokens": 1240})
print(stable_json([c.message for c in checks]))  # ["1240 exceeds 1000","not measured"]
print(in_range(2, {"min": 1, "max": 3}), format_range({"min": 1}))  # True >= 1
# endregion budgets
